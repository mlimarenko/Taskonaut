"""Chat-process connections are derived exactly, rechecked and previewed."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi import HTTPException

from taskonaut.agent_graph_connections import (
    preview_process_connections,
    preview_retained_connections,
    resolve_process_connections,
)
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    DeterministicNode,
    GraphConnectionsPreview,
    GraphReference,
    ModelSelection,
    YouTrackIssueScope,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import AgentGraphRevision
from taskonaut.contracts import ExecutionContext, Grant
from taskonaut.database import Database
from taskonaut.models import Base, User
from taskonaut.security import Security
from taskonaut.settings import Settings

ACTOR = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")

ISSUE_POLICY = {
    "require_approval": False,
    "excluded_tools": [],
    "product": {
        "provider": "youtrack", "personal_owner": None, "access": "organization",
        "account_scope": "full",
    },
}
PROJECT_POLICY = {
    "require_approval": False,
    "excluded_tools": [],
    "product": {
        "provider": "youtrack", "personal_owner": None, "access": "project",
        "project_id": "1",
    },
}


def row(grant_id: str, name: str, kind: str, policy: dict, *, instance_id: str | None = None) -> dict:
    return {
        "id": grant_id, "instance_id": instance_id or f"instance-{grant_id}", "name": name,
        "kind": kind, "read_only": True, "policy": policy,
    }


def grant(grant_id: str, kind: str, policy: dict, revision: int = 1) -> Grant:
    return Grant(id=grant_id, kind=kind, revision=revision, credential="", read_only=True, policy=policy)


class FakeProductConnections:
    def __init__(self, rows: list[dict], grants: dict[str, Grant]):
        self.rows, self.grants = rows, grants
        self.resolved: list[list[str]] = []
        self.looked_up: list[list[str]] = []

    async def selected_catalog(
        self, actor_id: str, selections: list[str], *, shared_session: bool = False,
        surface: str = "web", db=None,
    ):
        self.looked_up.append(list(selections))
        wanted = set(selections)
        return [row for row in self.rows if row.get("id") in wanted]

    async def resolve_grants(
        self, actor_id: str, selections: list[str], *, shared_session: bool = False,
        surface: str = "web", db=None,
    ):
        self.resolved.append(list(selections))
        found = []
        for selection in dict.fromkeys(selections):
            item = self.grants.get(selection)
            if item is None:
                raise HTTPException(403, "A selected product account changed or is unavailable on this surface.")
            found.append(item)
        return sorted(found, key=lambda item: item.id)


def agent_graph(
    tools: tuple = (), *, graph_id: str = "process", require_issue: bool = False,
    connector_default: bool = False,
) -> AgentGraphDefinition:
    node = AgentNode(
        id="worker", label="Worker", selection=ModelSelection(model="test"), tools=tools,
        outcomes=("done",), connector_tools_default=connector_default,
    )
    return AgentGraphDefinition(
        id=graph_id, name="Process", entry_node_id="worker", nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id="worker", on_outcome="done", target_node_id=None),),
        require_youtrack_issue=require_issue,
    )


def deterministic_graph(grant_id: str, *, require_issue: bool = True) -> AgentGraphDefinition:
    node = DeterministicNode(
        id="collect", label="Collect", outcomes=("success",), operation="youtrack_issue_read",
        grant_id=grant_id, success_outcome="success",
    )
    return AgentGraphDefinition(
        id="issue-process", name="Issue process", entry_node_id="collect", nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id="collect", on_outcome="success", target_node_id=None),),
        require_youtrack_issue=require_issue,
    )


def wide_graph(*, required: bool = False, grant_id: str = "gitlab") -> AgentGraphDefinition:
    """A wrong-kind pin beside a default-all node that must not inherit it."""
    narrow = AgentNode(
        id="pinned", label="Pinned", selection=ModelSelection(model="test"),
        tools=(ConnectorToolRef(
            operation="youtrack_issue_read", grant_id=grant_id, required=required,
        ),),
        outcomes=("next",),
    )
    wide = AgentNode(
        id="wide", label="Wide", selection=ModelSelection(model="test"),
        connector_tools_default=True, outcomes=("done",),
    )
    return AgentGraphDefinition(
        id="wide-process", name="Wide process", entry_node_id="pinned", nodes=(narrow, wide),
        edges=(
            AgentEdge(id="to-wide", source_node_id="pinned", on_outcome="next", target_node_id="wide"),
            AgentEdge(id="end", source_node_id="wide", on_outcome="done", target_node_id=None),
        ),
    )


def mixed_pin_graph() -> AgentGraphDefinition:
    """A required valid pin and an optional wrong-kind pin on one grant ID."""
    narrow = AgentNode(
        id="pinned", label="Pinned", selection=ModelSelection(model="test"),
        tools=(
            ConnectorToolRef(operation="gitlab_projects", grant_id="shared", required=True),
            ConnectorToolRef(operation="github_issues", grant_id="shared", required=False),
        ),
        outcomes=("next",),
    )
    wide = AgentNode(
        id="wide", label="Wide", selection=ModelSelection(model="test"),
        connector_tools_default=True, outcomes=("done",),
    )
    return AgentGraphDefinition(
        id="mixed-process", name="Mixed process", entry_node_id="pinned", nodes=(narrow, wide),
        edges=(
            AgentEdge(id="to-wide", source_node_id="pinned", on_outcome="next", target_node_id="wide"),
            AgentEdge(id="end", source_node_id="wide", on_outcome="done", target_node_id=None),
        ),
    )


def shared_pin_graph(*, youtrack_required: bool = False) -> AgentGraphDefinition:
    """One grant ID declared by both a GitLab and a YouTrack operation."""
    node = AgentNode(
        id="worker", label="Worker", selection=ModelSelection(model="test"),
        tools=(
            ConnectorToolRef(operation="gitlab_projects", grant_id="shared", required=True),
            ConnectorToolRef(
                operation="youtrack_issue_read", grant_id="shared", required=youtrack_required,
            ),
        ),
        outcomes=("done",),
    )
    return AgentGraphDefinition(
        id="shared-process", name="Shared process", entry_node_id="worker", nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id="worker", on_outcome="done", target_node_id=None),),
        require_youtrack_issue=True,
    )


def revision(definition: AgentGraphDefinition) -> AgentGraphRevision:
    return AgentGraphRevision(
        graph_id=definition.id, revision=1, definition=definition.model_dump_json(),
        digest=persisted_content_digest(definition.model_dump_json()), author_id="actor",
    )


class ProcessConnectionResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-connections-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None,
            data_dir=Path(self.directory.name),
            database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone",
            database_schema="",
            default_model="test",
        )
        self.database = Database(self.settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(self.database.engine.dispose)
        self.dialog_children: list[AgentGraphDefinition] = []

        async def dialog_definitions(db, actor, revision_row, manifest):
            return [manifest, *self.dialog_children]

        self.dialog = patch.object(
            self.database.graphs, "dialog_definitions", new=dialog_definitions,
        )
        self.dialog.start()
        self.addCleanup(self.dialog.stop)

    def attach(self, rows: list[dict], grants: dict[str, Grant]) -> FakeProductConnections:
        fake = FakeProductConnections(rows, grants)
        self.database.product_connections = fake
        return fake

    async def resolve(
        self, definition: AgentGraphDefinition, *, initial_ids=None, issue=None,
        context: ExecutionContext | None = None,
    ) -> list[Grant]:
        async with self.database.sessions() as db:
            return await resolve_process_connections(
                self.database, db, ACTOR, revision(definition), definition,
                context or ExecutionContext("private", "web"),
                initial_ids=initial_ids, youtrack_issue=issue,
            )

    async def preview(
        self, definition: AgentGraphDefinition, *, initial_ids=None, issue=None,
    ) -> GraphConnectionsPreview:
        async with self.database.sessions() as db:
            return await preview_process_connections(
                self.database, db, ACTOR, revision(definition), definition,
                ExecutionContext("private", "web"), initial_ids=initial_ids, youtrack_issue=issue,
            )

    async def test_saved_connections_only_narrow_new_web_processes(self):
        ids = ("chosen", "declared", "unused")
        self.attach([row(key, key, "gitlab", {}) for key in ids],
                    {key: grant(key, "gitlab", {}) for key in ids})
        definition = agent_graph(tuple(
            ConnectorToolRef(operation="gitlab_projects", grant_id=key, required=False) for key in ids[:2]
        ))
        async with self.database.sessions.begin() as db:
            db.add(User(id=ACTOR.id, username="actor", display_name="Actor", password="unused", role="admin"))
        for saved, expected in ((None, ids[:2]), (["chosen", "unused"], ("chosen",)), (["unused"], ()), ([], ())):
            async with self.database.sessions.begin() as db:
                user = await db.get(User, ACTOR.id)
                user.preferences = json.dumps({"general": {"connection_ids": saved}})
            preview = await self.preview(definition)
            self.assertCountEqual([item.id for item in preview.connections], expected)
            self.assertCountEqual([item.id for item in await self.resolve(definition)], expected)
            self.assertEqual(preview.missing_optional, 2 - len(expected))
        retained = await self.resolve(definition, initial_ids=("declared",))
        self.assertEqual([item.id for item in retained], ["declared"])
        automation = await self.resolve(definition, context=ExecutionContext("shared", "automation"))
        self.assertCountEqual([item.id for item in automation], ids[:2])
        required = agent_graph((ConnectorToolRef(operation="gitlab_projects", grant_id="chosen", required=True),))
        blocked = await self.preview(required)
        self.assertEqual(blocked.missing_required, 1)
        self.assertTrue(blocked.required_excluded)
        self.assertFalse((await self.preview(required, initial_ids=("chosen",))).required_excluded)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(required)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertIn("General settings", caught.exception.detail)
        missing = ConnectorToolRef(operation="gitlab_projects", grant_id="gone", required=True)
        for refs in ((missing,), (missing, ConnectorToolRef(operation="gitlab_projects", grant_id="chosen", required=True))):
            preview = await self.preview(agent_graph(refs))
            self.assertEqual(preview.missing_required, len(refs))
            self.assertFalse(preview.required_excluded)

    async def test_declared_pins_resolve_and_available_others_are_ignored(self):
        fake = self.attach(
            [row("pinned", "GitLab project", "gitlab", {}), row("other", "Unrelated", "gitlab", {})],
            {"pinned": grant("pinned", "gitlab", {}), "other": grant("other", "gitlab", {})},
        )
        result = await self.resolve(agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="pinned", required=True),
        )))
        self.assertEqual([item.id for item in result], ["pinned"])
        self.assertEqual(fake.resolved, [["pinned"]])

    async def test_required_unavailable_refuses_before_any_gate(self):
        fake = self.attach([], {})
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(agent_graph((
                ConnectorToolRef(operation="gitlab_projects", grant_id="gone", required=True),
            )))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(fake.resolved, [])

    async def test_optional_unavailable_is_skipped(self):
        self.attach(
            [row("kept", "GitLab", "gitlab", {})], {"kept": grant("kept", "gitlab", {})},
        )
        result = await self.resolve(agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="kept", required=True),
            ConnectorToolRef(operation="gitlab_merge_requests", grant_id="gone", required=False),
        )))
        self.assertEqual([item.id for item in result], ["kept"])

    async def test_ambiguous_declaration_refuses(self):
        self.attach(
            [
                row("dup", "One", "gitlab", {}, instance_id="a"),
                row("dup", "Two", "gitlab", {}, instance_id="b"),
            ],
            {"dup": grant("dup", "gitlab", {})},
        )
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(agent_graph((
                ConnectorToolRef(operation="gitlab_projects", grant_id="dup", required=True),
            )))
        self.assertEqual(caught.exception.status_code, 409)

    async def test_unpinned_required_connector_refuses(self):
        fake = self.attach([row("available", "GitLab", "gitlab", {})], {"available": grant("available", "gitlab", {})})
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(agent_graph((ConnectorToolRef(operation="gitlab_projects", required=True),)))
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(fake.resolved, [])

    async def test_provider_default_all_never_derives_an_account(self):
        fake = self.attach(
            [row("gitlab", "GitLab", "gitlab", {})], {"gitlab": grant("gitlab", "gitlab", {})},
        )
        result = await self.resolve(agent_graph(connector_default=True))
        self.assertEqual(result, [])
        # Narrowing is allowed: an old ID the new closure does not declare is
        # dropped before any lookup and yields no grants.
        self.assertEqual(
            await self.resolve(agent_graph(connector_default=True), initial_ids=("gitlab",)), [],
        )
        self.assertEqual((fake.resolved, fake.looked_up), ([], []))

    async def test_instance_rechecks_only_initially_admitted_ids(self):
        fake = self.attach(
            [
                row("a", "A", "gitlab", {}),
                row("b", "B", "gitlab", {}),
                row("c", "C", "gitlab", {}),
            ],
            {"a": grant("a", "gitlab", {}), "b": grant("b", "gitlab", {}), "c": grant("c", "gitlab", {})},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="a", required=True),
            ConnectorToolRef(operation="gitlab_merge_requests", grant_id="b", required=False),
            ConnectorToolRef(operation="gitlab_commits", grant_id="c", required=False),
        ))
        result = await self.resolve(definition, initial_ids=("a",))
        self.assertEqual([item.id for item in result], ["a"])
        self.assertEqual(fake.resolved, [["a"]])
        value = await self.preview(definition, initial_ids=("a",))
        self.assertEqual([item.id for item in value.connections], ["a"])
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_empty_snapshot_cannot_satisfy_a_newly_required_id(self):
        fake = self.attach([row("a", "A", "gitlab", {})], {"a": grant("a", "gitlab", {})})
        definition = agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="a", required=True),
        ))
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition, initial_ids=())
        self.assertEqual(caught.exception.status_code, 403)
        # The newly required ID is neither looked up nor admitted.
        self.assertEqual(fake.resolved, [])
        self.assertEqual(fake.looked_up, [])
        value = await self.preview(definition, initial_ids=())
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_required, 1)
        # Unspecified IDs still derive the declaration normally.
        self.assertEqual(
            [item.id for item in await self.resolve(definition)], ["a"],
        )

    async def test_retained_snapshot_does_not_widen_to_a_new_required_child_grant(self):
        fake = self.attach(
            [row("parent", "Parent GitLab", "gitlab", {}), row("child-new", "Child GitLab", "gitlab", {})],
            {"parent": grant("parent", "gitlab", {}), "child-new": grant("child-new", "gitlab", {})},
        )
        parent = agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="parent", required=True),
        ))
        old_child = AgentGraphDefinition(
            id="child", name="Child", entry_node_id="child",
            nodes=(AgentNode(
                id="child", label="Child", selection=ModelSelection(model="test"), outcomes=("done",),
            ),),
            edges=(AgentEdge(id="end", source_node_id="child", on_outcome="done", target_node_id=None),),
        )
        new_child = AgentGraphDefinition(
            id="child", name="Child", entry_node_id="child",
            nodes=(AgentNode(
                id="child", label="Child", selection=ModelSelection(model="test"),
                tools=(ConnectorToolRef(
                    operation="gitlab_merge_requests", grant_id="child-new", required=True,
                ),),
                outcomes=("done",),
            ),),
            edges=(AgentEdge(id="end", source_node_id="child", on_outcome="done", target_node_id=None),),
        )
        self.dialog_children.append(old_child)
        self.assertEqual(
            [item.id for item in await self.resolve(parent, initial_ids=("parent",))], ["parent"],
        )
        # An unpinned child resolves to another revision whose new required
        # grant lies outside the retained snapshot.
        self.dialog_children = [new_child]
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(parent, initial_ids=("parent",))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(fake.resolved, [["parent"]])
        self.assertNotIn("child-new", {grant_id for ids in fake.looked_up for grant_id in ids})
        value = await self.preview(parent, initial_ids=("parent",))
        self.assertEqual([item.id for item in value.connections], ["parent"])
        self.assertEqual(value.missing_required, 1)

    async def test_retained_snapshot_reports_a_required_unpinned_ref_as_missing(self):
        fake = self.attach([], {})
        definition = agent_graph((ConnectorToolRef(operation="gitlab_projects", required=True),))
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition, initial_ids=())
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual((fake.resolved, fake.looked_up), ([], []))
        value = await self.preview(definition, initial_ids=())
        self.assertEqual(value.missing_required, 1)

    async def test_retained_snapshot_drops_a_removed_old_id_without_lookup(self):
        fake = self.attach(
            [row("old", "Old GitLab", "gitlab", {}), row("keep", "Keep GitLab", "gitlab", {})],
            {"old": grant("old", "gitlab", {}), "keep": grant("keep", "gitlab", {})},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="keep", required=True),
        ))
        # The new reachable closure still declares "keep" but no longer "old".
        result = await self.resolve(definition, initial_ids=("keep", "old"))
        self.assertEqual([item.id for item in result], ["keep"])
        self.assertEqual(fake.resolved, [["keep"]])
        self.assertNotIn("old", {grant_id for ids in fake.looked_up for grant_id in ids})
        value = await self.preview(definition, initial_ids=("keep", "old"))
        self.assertEqual([item.id for item in value.connections], ["keep"])
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_retained_sealed_issue_reports_new_required_declarations(self):
        self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("new", "New GitLab", "gitlab", {}),
                row("alt", "Alt YouTrack", "youtrack", ISSUE_POLICY),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "new": grant("new", "gitlab", {}),
                "alt": grant("alt", "youtrack", ISSUE_POLICY),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="gitlab_projects", grant_id="new", required=True),
            ConnectorToolRef(operation="youtrack_article_read", grant_id="alt", required=True),
        ), require_issue=True)
        issue = YouTrackIssueScope(grant_id="issue", issue_id="ABC-1")
        # The retained, sealed issue still previews; new requirements are gaps,
        # not a 422 from selection.
        value = await self.preview(definition, initial_ids=("issue",), issue=issue)
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertEqual(value.missing_required, 2)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition, initial_ids=("issue",), issue=issue)
        self.assertEqual(caught.exception.status_code, 403)

    async def test_retained_sealed_issue_rejects_an_inconsistent_original_set(self):
        fake = self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("extra", "Extra GitLab", "gitlab", {}),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "extra": grant("extra", "gitlab", {}),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
        ), require_issue=True)
        issue = YouTrackIssueScope(grant_id="issue", issue_id="ABC-1")
        for ids in (("issue", "extra"), ("extra",)):
            with self.assertRaises(HTTPException) as caught:
                await self.resolve(definition, initial_ids=ids, issue=issue)
            self.assertEqual(caught.exception.status_code, 403)
            value = await self.preview(definition, initial_ids=ids, issue=issue)
            self.assertEqual(value.connections, ())
            self.assertEqual(value.missing_required, 1)
        self.assertEqual((fake.resolved, fake.looked_up), ([], []))

    async def test_retained_sealed_issue_does_not_exempt_other_required_youtrack(self):
        fake = self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("alt", "Alt account", "youtrack", ISSUE_POLICY),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "alt": grant("alt", "youtrack", ISSUE_POLICY),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="youtrack_article_read", grant_id="alt", required=True),
        ), require_issue=True)
        issue = YouTrackIssueScope(grant_id="issue", issue_id="ABC-1")
        value = await self.preview(definition, initial_ids=("issue", "alt"), issue=issue)
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_required, 2)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition, initial_ids=("issue", "alt"), issue=issue)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual((fake.resolved, fake.looked_up), ([], []))

    async def test_declared_child_definition_grants_are_resolved(self):
        self.attach(
            [row("child-grant", "Child GitLab", "gitlab", {})],
            {"child-grant": grant("child-grant", "gitlab", {})},
        )
        child = AgentGraphDefinition(
            id="child", name="Child", entry_node_id="child",
            nodes=(AgentNode(
                id="child", label="Child", selection=ModelSelection(model="test"),
                tools=(ConnectorToolRef(
                    operation="gitlab_projects", grant_id="child-grant", required=True,
                ),),
                outcomes=("done",),
            ),),
            edges=(AgentEdge(id="end", source_node_id="child", on_outcome="done", target_node_id=None),),
        )
        self.dialog_children.append(child)
        self.assertEqual([item.id for item in await self.resolve(agent_graph())], ["child-grant"])

    async def test_wrong_kind_pin_is_not_admitted_or_expanded(self):
        self.attach(
            [row("gitlab", "GitLab", "gitlab", {})],
            {"gitlab": grant("gitlab", "gitlab", {})},
        )
        self.assertEqual(await self.resolve(wide_graph()), [])
        value = await self.preview(wide_graph())
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_optional, 1)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(wide_graph(required=True))
        self.assertEqual(caught.exception.status_code, 422)

    async def test_required_valid_pin_survives_an_optional_wrong_kind_on_the_same_id(self):
        fake = self.attach(
            [row("shared", "Shared GitLab", "gitlab", {})],
            {"shared": grant("shared", "gitlab", {})},
        )
        result = await self.resolve(mixed_pin_graph())
        self.assertEqual([item.id for item in result], ["shared"])
        self.assertEqual(fake.resolved, [["shared"]])
        value = await self.preview(mixed_pin_graph())
        self.assertEqual([item.id for item in value.connections], ["shared"])
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_conditional_no_issue_keeps_a_shared_id_ordinary_declaration(self):
        fake = self.attach(
            [row("shared", "Shared GitLab", "gitlab", {})],
            {"shared": grant("shared", "gitlab", {})},
        )
        result = await self.resolve(shared_pin_graph())
        self.assertEqual([item.id for item in result], ["shared"])
        self.assertEqual(fake.resolved, [["shared"]])
        value = await self.preview(shared_pin_graph())
        self.assertEqual([item.id for item in value.connections], ["shared"])
        self.assertFalse(value.connections[0].supports_youtrack_issue_scope)
        self.assertFalse(value.issue_required)
        self.assertEqual(value.missing_required, 0)

    async def test_conditional_no_issue_recheck_reports_a_required_youtrack_ref(self):
        fake = self.attach(
            [row("shared", "Shared GitLab", "gitlab", {})],
            {"shared": grant("shared", "gitlab", {})},
        )
        definition = shared_pin_graph(youtrack_required=True)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition, initial_ids=("shared",))
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(fake.resolved, [])
        value = await self.preview(definition, initial_ids=("shared",))
        self.assertEqual([item.id for item in value.connections], ["shared"])
        self.assertEqual(value.missing_required, 1)

    async def test_explicit_issue_cannot_satisfy_a_required_ordinary_ref_on_the_same_id(self):
        self.attach(
            [row("shared", "Shared GitLab", "gitlab", {})],
            {"shared": grant("shared", "gitlab", {})},
        )
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(
                shared_pin_graph(), issue=YouTrackIssueScope(grant_id="shared", issue_id="ABC-1"),
            )
        self.assertEqual(caught.exception.status_code, 422)

    async def test_explicit_issue_requires_an_actually_declared_youtrack_target(self):
        self.attach(
            [row("shared", "Shared GitLab", "gitlab", {})],
            {"shared": grant("shared", "gitlab", {})},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="gitlab_projects", grant_id="shared", required=True),
        ))
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(
                definition, issue=YouTrackIssueScope(grant_id="shared", issue_id="ABC-1"),
            )
        self.assertEqual(caught.exception.status_code, 403)

    async def test_issue_scope_admits_only_its_exact_grant(self):
        fake = self.attach(
            [
                row("issue", "YouTrack issue account", "youtrack", ISSUE_POLICY),
                row("other", "Another YouTrack account", "youtrack", ISSUE_POLICY),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "other": grant("other", "youtrack", ISSUE_POLICY),
            },
        )
        result = await self.resolve(
            deterministic_graph("issue"), issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual([item.id for item in result], ["issue"])
        self.assertEqual(fake.resolved, [["issue"]])

    async def test_undeclared_issue_grant_never_grants_the_provider(self):
        self.attach(
            [row("other", "Another YouTrack account", "youtrack", ISSUE_POLICY)],
            {"other": grant("other", "youtrack", ISSUE_POLICY)},
        )
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(
                agent_graph(connector_default=True),
                issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
            )
        self.assertEqual(caught.exception.status_code, 403)

    async def test_required_issue_target_previews_and_admits_with_issue(self):
        fake = self.attach(
            [row("issue", "Issue account", "youtrack", ISSUE_POLICY)],
            {"issue": grant("issue", "youtrack", ISSUE_POLICY)},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=True),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertEqual(value.connections[0].name, "Issue account")
        self.assertTrue(value.connections[0].supports_youtrack_issue_scope)
        self.assertTrue(value.issue_required)
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition)
        self.assertEqual(caught.exception.status_code, 422)
        result = await self.resolve(
            definition, issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual([item.id for item in result], ["issue"])
        self.assertEqual(fake.resolved, [["issue"]])

    async def test_absent_required_issue_target_remains_missing(self):
        self.attach([], {})
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=True),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual(value.connections, ())
        self.assertTrue(value.issue_required)
        self.assertEqual(value.missing_required, 1)

    async def test_ineligible_required_issue_target_remains_missing(self):
        self.attach(
            [row("issue", "Project account", "youtrack", PROJECT_POLICY)],
            {"issue": grant("issue", "youtrack", PROJECT_POLICY)},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=True),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_required, 1)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(
                definition, issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
            )
        self.assertEqual(caught.exception.status_code, 403)

    async def test_required_issue_dominates_its_optional_ref(self):
        self.attach(
            [row("issue", "Issue account", "youtrack", ISSUE_POLICY)],
            {"issue": grant("issue", "youtrack", ISSUE_POLICY)},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="youtrack_article_read", grant_id="issue", required=True),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertTrue(value.issue_required)
        self.assertEqual(value.missing_required, 0)
        result = await self.resolve(
            definition, issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual([item.id for item in result], ["issue"])

    async def test_single_required_issue_target_hides_optional_alternatives(self):
        self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("alt", "Alternative account", "youtrack", ISSUE_POLICY),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "alt": grant("alt", "youtrack", ISSUE_POLICY),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=True),
            ConnectorToolRef(operation="youtrack_article_read", grant_id="alt", required=False),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertTrue(value.issue_required)
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(definition, issue=YouTrackIssueScope(grant_id="alt", issue_id="ABC-1"))
        self.assertEqual(caught.exception.status_code, 422)
        result = await self.resolve(
            definition, issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual([item.id for item in result], ["issue"])

    async def test_two_required_issue_targets_stay_fail_closed(self):
        self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("alt", "Alternative account", "youtrack", ISSUE_POLICY),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "alt": grant("alt", "youtrack", ISSUE_POLICY),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=True),
            ConnectorToolRef(operation="youtrack_article_read", grant_id="alt", required=True),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual(value.connections, ())
        self.assertTrue(value.issue_required)
        self.assertEqual(value.missing_required, 2)
        for issue in ("issue", "alt"):
            with self.assertRaises(HTTPException) as caught:
                await self.resolve(
                    definition, issue=YouTrackIssueScope(grant_id=issue, issue_id="ABC-1"),
                )
            self.assertEqual(caught.exception.status_code, 422)

    async def test_selected_issue_account_mismatch_is_counted_once(self):
        self.attach(
            [row("shared", "Other account", "gitlab", {})],
            {"shared": grant("shared", "gitlab", {})},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="shared", required=False),
        ), require_issue=True)
        value = await self.preview(
            definition, initial_ids=("shared",),
            issue=YouTrackIssueScope(grant_id="shared", issue_id="ABC-1"),
        )
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_required, 1)

    async def test_pinned_preview_shows_admitted_issue_target_when_publication_optional(self):
        self.attach(
            [row("issue", "Issue account", "youtrack", ISSUE_POLICY)],
            {"issue": grant("issue", "youtrack", ISSUE_POLICY)},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
        ), require_issue=True)
        value = await self.preview(
            definition, initial_ids=("issue",),
            issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertTrue(value.connections[0].supports_youtrack_issue_scope)
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_pinned_preview_reports_revoked_issue_target_as_missing_required(self):
        self.attach([], {})
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
        ), require_issue=True)
        value = await self.preview(
            definition, initial_ids=("issue",),
            issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_required, 1)

    async def test_pinned_preview_reports_ineligible_issue_target_as_missing_required(self):
        self.attach(
            [row("issue", "Project account", "youtrack", PROJECT_POLICY)],
            {"issue": grant("issue", "youtrack", PROJECT_POLICY)},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
        ), require_issue=True)
        value = await self.preview(
            definition, initial_ids=("issue",),
            issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
        )
        self.assertEqual(value.connections, ())
        self.assertEqual(value.missing_required, 1)

    async def test_flagged_no_issue_keeps_non_youtrack_and_hides_optional_issue(self):
        fake = self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("gitlab", "GitLab project", "gitlab", {}),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "gitlab": grant("gitlab", "gitlab", {}),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="gitlab_projects", grant_id="gitlab", required=True),
        ), require_issue=True)
        result = await self.resolve(definition)
        self.assertEqual([item.id for item in result], ["gitlab"])
        self.assertEqual(fake.resolved, [["gitlab"]])
        value = await self.preview(definition)
        self.assertEqual([item.id for item in value.connections], ["gitlab"])
        self.assertFalse(value.issue_required)
        self.assertEqual(value.missing_required, 0)

    async def test_flagged_preview_offers_optional_issue_when_narrowing_possible(self):
        self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("gitlab", "GitLab project", "gitlab", {}),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "gitlab": grant("gitlab", "gitlab", {}),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="gitlab_projects", grant_id="gitlab", required=False),
        ), require_issue=True)
        value = await self.preview(definition)
        self.assertEqual({item.id for item in value.connections}, {"issue", "gitlab"})
        self.assertTrue(next(item for item in value.connections if item.id == "issue")
                        .supports_youtrack_issue_scope)
        self.assertFalse(value.issue_required)
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_explicit_issue_narrows_to_the_declared_grant(self):
        fake = self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("gitlab", "GitLab project", "gitlab", {}),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "gitlab": grant("gitlab", "gitlab", {}),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="gitlab_projects", grant_id="gitlab", required=False),
        ), require_issue=True)
        issue = YouTrackIssueScope(grant_id="issue", issue_id="ABC-1")
        result = await self.resolve(definition, issue=issue)
        self.assertEqual([item.id for item in result], ["issue"])
        self.assertEqual(fake.resolved, [["issue"]])
        value = await self.preview(definition, initial_ids=("issue",), issue=issue)
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_explicit_issue_fails_when_another_required_operation_exists(self):
        fake = self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("gitlab", "GitLab project", "gitlab", {}),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "gitlab": grant("gitlab", "gitlab", {}),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="gitlab_projects", grant_id="gitlab", required=True),
        ), require_issue=True)
        with self.assertRaises(HTTPException) as caught:
            await self.resolve(
                definition, issue=YouTrackIssueScope(grant_id="issue", issue_id="ABC-1"),
            )
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(fake.resolved, [])
        value = await self.preview(definition)
        self.assertEqual([item.id for item in value.connections], ["gitlab"])
        self.assertFalse(value.issue_required)

    async def test_pinned_preview_never_leaks_optional_youtrack_target(self):
        self.attach(
            [
                row("issue", "Issue account", "youtrack", ISSUE_POLICY),
                row("gitlab", "GitLab project", "gitlab", {}),
            ],
            {
                "issue": grant("issue", "youtrack", ISSUE_POLICY),
                "gitlab": grant("gitlab", "gitlab", {}),
            },
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=False),
            ConnectorToolRef(operation="gitlab_projects", grant_id="gitlab", required=True),
        ), require_issue=True)
        value = await self.preview(definition, initial_ids=("gitlab",))
        self.assertEqual([item.id for item in value.connections], ["gitlab"])
        self.assertEqual((value.missing_required, value.missing_optional), (0, 0))

    async def test_non_flagged_required_youtrack_admits_without_issue(self):
        self.attach(
            [row("issue", "Project account", "youtrack", PROJECT_POLICY)],
            {"issue": grant("issue", "youtrack", PROJECT_POLICY)},
        )
        definition = agent_graph((
            ConnectorToolRef(operation="youtrack_issue_read", grant_id="issue", required=True),
        ))
        result = await self.resolve(definition)
        self.assertEqual([item.id for item in result], ["issue"])
        value = await self.preview(definition)
        self.assertEqual([item.id for item in value.connections], ["issue"])
        self.assertFalse(value.connections[0].supports_youtrack_issue_scope)
        self.assertFalse(value.issue_required)


    async def test_retained_preview_labels_only_authorized_unique_ids(self):
        self.attach(
            [
                row("a", "A", "gitlab", {}),
                row("dup", "One", "gitlab", {}, instance_id="1"),
                row("dup", "Two", "gitlab", {}, instance_id="2"),
            ],
            {
                "a": grant("a", "gitlab", {}),
                "dup": grant("dup", "gitlab", {}),
            },
        )
        reference = GraphReference(id="mission", revision=3)
        async with self.database.sessions() as db:
            value = await preview_retained_connections(
                self.database, db, ACTOR, reference, ExecutionContext("shared", "automation"),
                ("a", "dup", "gone"),
            )
        self.assertEqual(value.graph, reference)
        self.assertEqual([item.id for item in value.connections], ["a"])
        self.assertEqual(
            (value.missing_required, value.missing_optional, value.issue_required), (2, 0, False),
        )

    async def test_retained_preview_empty_set_reads_nothing(self):
        fake = self.attach([row("a", "A", "gitlab", {})], {"a": grant("a", "gitlab", {})})
        async with self.database.sessions() as db:
            value = await preview_retained_connections(
                self.database, db, ACTOR, GraphReference(id="mission", revision=1),
                ExecutionContext("shared", "automation"), (),
            )
        self.assertEqual(value.connections, ())
        self.assertEqual((value.missing_required, value.issue_required), (0, False))
        self.assertEqual(fake.looked_up, [])


if __name__ == "__main__":
    unittest.main()
