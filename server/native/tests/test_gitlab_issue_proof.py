"""Read-only originating-issue proof for isolated Taskonaut merge requests."""

import copy
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

from app.connector_errors import ConnectorError
from app.connectors import SCOPED_ADAPTERS
from app.integrations.gitlab import REFRESH_OPERATION, GitLab
from app.integrations.youtrack import CLAIM_OPERATION, STOP_OPERATION
from cryptography.fernet import Fernet
from sqlalchemy import event

from taskonaut.agent_graph_contracts import GraphBinding, GraphReference
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
)
from taskonaut.contracts import ExecutionContext, Grant, RunScope
from taskonaut.database import Database
from taskonaut.delegation_models import DelegatedSession
from taskonaut.integrations.gitlab_issue_proof import (
    claimed_issue_key,
    published_issue_key,
    require_refresh_authority,
    require_refresh_origin,
)
from taskonaut.goal_contracts import GoalContractSnapshot
from taskonaut.models import Base, Connection, Effect, Session, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_connector_execution import CanonicalConnectorExecution
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.target_claim_models import TargetClaim
from taskonaut.integrations.targets import connector_claim_target
from taskonaut.integrations.youtrack_claim import claim_fence

PROJECT = "9876"
IID = 7
MR_ID = 741
ISSUE = "9-9"
ISSUE_KEY = "ABC-9"
PROJECT_TRACKER = "0-1"
BASE = "a" * 40
INITIAL = "b" * 40
REPAIRED = "c" * 40
GITLAB_POLICY = {
    "product": {
        "account_scope": "full", "base_url": "https://gitlab.example",
        "personal_owner": False,
    },
}
YOUTRACK_POLICY = {
    "product": {
        "account_scope": "full", "base_url": "https://youtrack.example",
        "personal_owner": False, "claim": True, "write": True,
    },
}


class FixtureTransport:
    def __init__(self, merge_request):
        self.merge_request = merge_request
        self.calls = []

    async def request(self, method, path, *, credentials, params=None, json=None, raw=False,
                      max_bytes=2 * 1024 * 1024):
        self.calls.append((method, path))
        if method == "GET" and path == f"/projects/{PROJECT}/merge_requests/{IID}":
            return copy.deepcopy(self.merge_request), ""
        raise AssertionError((method, path))


class FakeGitLab(GitLab):
    def __init__(self, transport):
        super().__init__(connectors=None)
        self.transport = transport

    async def request(self, method, path, *, credentials, params=None, json=None, raw=False,
                      max_bytes=2 * 1024 * 1024):
        return await self.transport.request(
            method, path, credentials=credentials, params=params, json=json, raw=raw,
        )


class DummyAdapter:
    def __init__(self):
        self.connectors = None
        self.lifecycle = None

    async def request(self, *args, **kwargs):
        return None, ""

    async def call(self, *args, **kwargs):
        raise AssertionError("unexpected provider")


class FakeConnectors:
    def __init__(self, transport):
        for provider in ("github", *SCOPED_ADAPTERS):
            setattr(self, provider, DummyAdapter())
        self.gitlab = FakeGitLab(transport)
        self.personal_slack = SimpleNamespace()
        self.identities = SimpleNamespace()
        self.locks = {}

    async def request(self, *args, **kwargs):
        return None

    async def call(self, name, arguments, *, instance_id, personal_owner=False, run=None):
        return await self.gitlab.call(name, arguments, instance_id=instance_id, run=run)

    async def credentials(self, instance_id):
        return {"base_url": "https://gitlab.example", "account_scope": "full", "token": "token"}


class FakeConnections(ProductConnections):
    def __init__(self, database, transport):
        self.database = database
        self.connectors = FakeConnectors(transport)
        self.identities = SimpleNamespace()
        self.execution = CanonicalConnectorExecution(self)

    async def resolve_grants(self, actor_id, ids, *, shared_session=False, surface="web", db=None):
        grants = []
        for connection_id in sorted(set(ids)):
            row = await db.get(Connection, connection_id)
            grants.append(Grant(
                id=row.id, kind=row.kind, revision=row.revision, credential=row.credential,
                read_only=row.read_only, policy=json.loads(row.policy),
            ))
        return grants

    async def instance_id_for_grant(self, grant):
        return "instance"

    async def credentials(self, scope, grant, *, write=False):
        await self.check(scope, grant)
        return {"base_url": "https://gitlab.example", "account_scope": "full", "token": "token"}

    async def credentials_for_grant(self, grant, *, authorize=None, write=False):
        if authorize is not None:
            await authorize()
        return {"base_url": "https://gitlab.example", "account_scope": "full", "token": "token"}


class ProofFixtureBase(unittest.IsolatedAsyncioTestCase):
    gitlab_policy: ClassVar[dict] = GITLAB_POLICY
    youtrack_policy: ClassVar[dict] = YOUTRACK_POLICY

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="gitlab-issue-proof-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name),
            database_url="sqlite+aiosqlite:///:memory:", product_mode="standalone",
            database_schema="", default_model="test",
            public_url="https://taskonaut.example.test",
        )
        self.gitlab_grant = Grant(
            id="git-grant", kind="gitlab", revision=1, credential="git-sealed",
            read_only=False, policy=self.gitlab_policy,
        )
        self.youtrack_grant = Grant(
            id="yt-grant", kind="youtrack", revision=1, credential="yt-sealed",
            read_only=False, policy=self.youtrack_policy,
        )
        self.original_grants = sorted([
            self.gitlab_grant,
            self.youtrack_grant,
            Grant(id="orig-extra", kind="gitlab", revision=1, credential="orig-sealed",
                  read_only=True, policy=self.gitlab_policy),
        ], key=lambda grant: grant.id)
        self.extra_grants = [
            Grant(id=f"extra-{index}", kind=("gitlab" if index % 2 else "youtrack"),
                  revision=1 + index, credential=f"extra-sealed-{index}", read_only=True,
                  policy=self.gitlab_policy if index % 2 else self.youtrack_policy)
            for index in range(1, 7)
        ]
        self.live_grants = sorted(
            [*self.original_grants, *self.extra_grants], key=lambda grant: grant.id,
        )
        self.root_scope = RunScope(
            "session", "root", "actor", "test", grants=list(self.original_grants),
            visibility="private", surface="web",
        )
        self.scope = RunScope(
            "session", "reader", "actor", "test", grants=list(self.live_grants),
            visibility="private", surface="web",
        )
        self.current_scope = replace(self.scope, turn_id="reader")
        self.initial_binding = self.binding(
            "gitlab_create_commit", self.gitlab_grant.id, call_id="call-initial-commit",
        )
        self.initial_effect_id = self.initial_binding.effect_id()
        self.branch = f"taskonaut/change-proof-{self.initial_effect_id[:16]}"
        self.assertNotEqual(self.root_scope.grants_key, self.scope.grants_key)
        self.reference = (
            "Taskonaut: [session](<https://taskonaut.example.test/#session>) · turn `root`"
        )
        self.description = self.reference + "\n\nOriginal description."
        self.addAsyncCleanup(self._dispose_database)
        await self.configure()

    async def _dispose_database(self):
        if getattr(self, "database", None) is not None:
            await self.database.engine.dispose()
            self.database = None

    async def configure(self):
        await self._dispose_database()
        self.database = Database(self.settings, self.security)
        self.transport = FixtureTransport(self.merge_request())
        self.service = FakeConnections(self.database, self.transport)
        self.database.product_connections = self.service
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin", enabled=True, auth_version=1))
            await db.flush()
            db.add(User(id="other", username="other", display_name="Other", password="unused",
                        role="admin", enabled=True, auth_version=1))
            await db.flush()
            for grant in self.live_grants:
                db.add(Connection(
                    id=grant.id, owner_id="actor", kind=grant.kind, name=grant.id,
                    credential=grant.credential, read_only=grant.read_only,
                    revision=grant.revision, policy=json.dumps(grant.policy),
                ))
            await db.flush()
            db.add(Session(
                id="session", owner_id="actor", model="test", visibility="private",
                surface="web", status="running", active_turn="reader",
                workspace_scope=self.scope.workspace_key,
            ))
            await db.flush()
            db.add(Turn(
                id="root", session_id="session", actor_id="actor", model="test",
                status="completed", result_accepted=True, result_fingerprint="root-result",
                request_key="root", request_fingerprint="root", prompt="root",
                workflow_id="root", connections=json.dumps([g.id for g in self.original_grants]),
            ))
            db.add(Turn(
                id="reader", session_id="session", actor_id="actor", model="test",
                status="running", request_key="reader", request_fingerprint="reader",
                prompt=self.security.seal("reader"), workflow_id="reader",
                connections=json.dumps([g.id for g in self.live_grants]),
            ))

    def merge_request(self, **changes):
        value = {
            "id": MR_ID, "iid": IID, "project_id": int(PROJECT),
            "source_project_id": int(PROJECT), "target_project_id": int(PROJECT),
            "source_branch": self.branch, "target_branch": "main", "sha": INITIAL,
            "state": "opened", "title": "Change title", "description": self.description,
            "updated_at": "2026-12-16T00:00:00Z",
        }
        value.update(changes)
        return value

    def binding(self, operation, grant_id, *, scope=None, call_id=None, run_id="run"):
        scope = scope or self.root_scope
        return ConnectorBinding(
            scope=scope, operation=operation, grant_id=grant_id,
            run_id=run_id, call_id=call_id or f"call-{operation}", input_id=scope.turn_id,
        )

    async def seed_evidence(self, *, evidence, state="confirmed",
                            created_at="2026-12-16T00:00:00+00:00",
                            arguments=None, fingerprint=None):
        binding = evidence.binding
        tool_name = scoped_operation_name(
            next(g.kind for g in self.live_grants if g.id == binding.grant_id),
            binding.grant_id, binding.operation,
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=binding.effect_id(), session_id=binding.scope.session_id,
                turn_id=binding.scope.turn_id, actor_id=binding.scope.actor_id,
                tool_name=tool_name,
                arguments=self.security.seal(arguments if arguments is not None else "{}"),
                fingerprint=fingerprint or "f" * 64,
                state=state, resolution=self.security.seal(evidence.model_dump_json()),
                created_at=created_at, settled_at=created_at if state == "confirmed" else None,
            ))

    def evidence(self, binding, *, dispatch, acknowledgement, readback,
                 host_value=None, outcome="confirmed"):
        return ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin",
            phase="dispatch_claimed",
            dispatch=ConnectorDispatch(
                method=dispatch["method"], path=dispatch["path"],
                payload=dispatch["payload"], params=None,
                before=dispatch.get("before"), desired=dispatch["desired"],
                claimed_at="2026-12-15T23:59:59+00:00",
            ),
            acknowledgement=acknowledgement,
            observations=[ConnectorObservation(
                outcome=outcome, basis="current_state",
                observed_at="2026-12-16T00:00:00+00:00",
            )],
            readbacks=[readback],
            host_result={"value": host_value} if host_value is not None else None,
        )

    async def seed_claim(self, *, scope=None, call_id=None, key=ISSUE_KEY,
                         issue=ISSUE, project=PROJECT_TRACKER, grant=None, with_host=True,
                         comment_id="7-10"):
        scope = scope or self.root_scope
        grant = grant or self.youtrack_grant
        value = {
            "issue_id": issue, "id_readable": key, "project": {"id": project},
            "state": "In Progress", "session_id": scope.session_id,
            "comment_id": comment_id, "claim_turn_id": scope.turn_id,
        }
        binding = self.binding(
            CLAIM_OPERATION, grant.id, scope=scope,
            call_id=call_id or f"claim-{scope.turn_id}",
        )
        evidence = self.evidence(
            binding,
            dispatch={
                "method": "POST", "path": f"/api/issues/{issue}/comments",
                "payload": {"text": "claim"},
                "before": {"State": "Open"}, "desired": {"State": "In Progress"},
            },
            acknowledgement={"comment_id": comment_id}, readback=value,
            host_value=value if with_host else None,
        )
        await self.seed_evidence(evidence=evidence)

    async def seed_commit(self, *, scope=None, call_id=None, commit_id=INITIAL,
                          parent=BASE, branch=None, project=PROJECT, creates_branch=True,
                          with_host=True, sealed_request=False, message="Implement change",
                          content="changed\n", fingerprint=None, run_id="run",
                          requested=None, sent=None, expected_content=None):
        scope = scope or self.root_scope
        branch = branch or self.branch
        binding = self.binding(
            "gitlab_create_commit", self.gitlab_grant.id, scope=scope,
            call_id=call_id or f"commit-{scope.turn_id}-{commit_id[:4]}", run_id=run_id,
        )
        payload = {
            "branch": branch, "commit_message": message,
            "actions": sent or [{"action": "create", "file_path": "probe.txt", "content": content}],
            "force": False,
        }
        if creates_branch:
            payload["start_sha"] = parent
        desired = {
            "project_id": project, "branch": branch, "start_sha": parent,
            "commit_message": message, "changes": [
                {"action": action["action"], "file_path": action["file_path"],
                 "content_sha256": hashlib.sha256((expected_content or action["content"]).encode()).hexdigest()}
                for action in payload["actions"]
            ],
        }
        ack = {"id": commit_id, "branch": branch, "start_sha": parent, "project_id": project}
        evidence = self.evidence(
            binding,
            dispatch={
                "method": "POST", "path": f"/projects/{project}/repository/commits",
                "payload": payload, "before": {"source_sha": parent}, "desired": desired,
            },
            acknowledgement=ack, readback=ack,
            host_value={**ack, "atomic": False,
                        "evidence": "Exact isolated branch state observed."} if with_host else None,
        )
        arguments = None
        if sealed_request:
            request = {
                "project_id": project, "start_sha": parent, "commit_message": message,
                "branch": branch,
                "actions": requested or payload["actions"],
            }
            arguments = json.dumps(request, sort_keys=True, default=str)
            tool_name = scoped_operation_name("gitlab", self.gitlab_grant.id, "gitlab_create_commit")
            fingerprint = fingerprint or hashlib.sha256(
                f"{tool_name}:{arguments}".encode()
            ).hexdigest()
        await self.seed_evidence(
            evidence=evidence, arguments=arguments, fingerprint=fingerprint,
        )

    async def seed_merge_request(self, *, scope=None, call_id=None, project=PROJECT,
                                 iid=IID, mr_id=MR_ID, source_branch=None, target_branch="main",
                                 source_sha=INITIAL, with_host=True, ack_changes=None,
                                 readback_changes=None, host_changes=None):
        scope = scope or self.root_scope
        source_branch = source_branch or self.branch
        binding = self.binding(
            "gitlab_create_merge_request", self.gitlab_grant.id, scope=scope,
            call_id=call_id or "call-merge-request",
        )
        desired = {
            "source_branch": source_branch, "target_branch": target_branch,
            "title": "Change title", "description": self.description, "source_sha": source_sha,
        }
        payload = {
            "source_branch": source_branch, "target_branch": target_branch,
            "title": "Change title", "description": self.description,
        }
        ack = {
            "id": mr_id, "iid": iid, "project_id": int(project),
            "title": "Change title", "description": self.description,
            "updated_at": "2026-12-16T00:00:00Z",
            "source_branch": source_branch, "target_branch": target_branch,
            "source_sha": source_sha,
        }
        ack.update(ack_changes or {})
        readback = {**ack, **(readback_changes or {})}
        host = {**readback, **(host_changes or {})}
        evidence = self.evidence(
            binding,
            dispatch={
                "method": "POST", "path": f"/projects/{project}/merge_requests",
                "payload": payload, "before": None, "desired": desired,
            },
            acknowledgement=ack, readback=readback,
            host_value={**host, "atomic": False,
                        "evidence": "Exact resource state observed; attribution is not proven."}
            if with_host else None,
        )
        await self.seed_evidence(evidence=evidence)

    async def seed_proof(self, *, initial_host=True, mr_host=True):
        await self.seed_claim()
        await self.seed_commit(call_id="call-initial-commit", with_host=initial_host)
        await self.seed_merge_request(with_host=mr_host)

    async def seed_stop(self):
        binding = self.binding(STOP_OPERATION, self.youtrack_grant.id, call_id="stop-root")
        args = {"issue_id": ISSUE, "project": PROJECT_TRACKER}
        payload = {"query": "State: Open", "issues": [{"id": ISSUE}]}
        value = {"issue_id": ISSUE, "id_readable": ISSUE_KEY, "project": {"id": PROJECT_TRACKER},
                 "state": "Open", "session_id": "session", "comment_id": "7-11"}
        evidence = self.evidence(
            binding, dispatch={"method": "POST", "path": "/api/commands", "payload": payload,
                               "before": {"issue_id": ISSUE, "project_id": PROJECT_TRACKER},
                               "desired": {"Agent": "taskonaut", "Agent Session": "session",
                                           "Agent Host": "host", "State": "Open"}},
            acknowledgement={"comment_id": "7-11"}, readback=value, host_value=value,
        )
        evidence.dispatch.claim_targets = (connector_claim_target(
            STOP_OPERATION, args, grant_id=self.youtrack_grant.id, provider="youtrack"),)
        target, digest = claim_fence(self.youtrack_grant.id, ISSUE, "7-10")
        await self.database.target_claims.reserve_once(
            self.root_scope, target=target, effect="write", intent=STOP_OPERATION, digest=digest,
        )
        await self.seed_evidence(evidence=evidence, arguments=json.dumps(args))
        return binding, evidence

    async def prove(self, merge_request=None):
        return await published_issue_key(
            self.database, self.scope, self.gitlab_grant,
            {"project_id": PROJECT, "iid": IID, "require_repair_branch": True},
            merge_request or self.merge_request(),
        )


    async def stop_after_publication(self):
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "root")
            root.status, root.result_accepted = "stopped", None
        binding, evidence = await self.seed_stop()
        async with self.database.sessions.begin() as db:
            for operation, grant_id, call_id, second in (
                (CLAIM_OPERATION, self.youtrack_grant.id, "claim-root", "00"),
                ("gitlab_create_commit", self.gitlab_grant.id, "call-initial-commit", "01"),
                ("gitlab_create_merge_request", self.gitlab_grant.id, "call-merge-request", "02"),
                (STOP_OPERATION, self.youtrack_grant.id, "stop-root", "03"),
            ):
                effect = await db.get(Effect, self.binding(operation, grant_id, call_id=call_id).effect_id())
                effect.created_at = effect.settled_at = f"2026-12-16T00:00:{second}+00:00"
        return binding, evidence


class ProofFixture(ProofFixtureBase):
    async def test_stopped_publication_requires_exact_ordered_release_and_no_uncertainty(self):
        await self.seed_proof()
        binding, evidence = await self.stop_after_publication()
        await self.seed_claim(scope=self.scope, comment_id="7-20")
        args = {"project_id": PROJECT, "iid": IID, "mr_id": MR_ID, "source_branch": self.branch,
                "target_branch": "main", "source_sha": INITIAL, "target_sha": REPAIRED}
        await require_refresh_origin(self.database, self.scope, self.gitlab_grant, args, self.merge_request())
        self.assertEqual(await self.prove(), ISSUE_KEY)
        async with self.database.sessions.begin() as db:
            original = await db.get(Session, "session")
            original.visibility, original.active_turn = "shared", None
            db.add(Session(id="private-reader", owner_id="actor", model="test",
                           visibility="private", surface="web", status="running", active_turn="reader"))
            await db.flush()
            (await db.get(Turn, "reader")).session_id = "private-reader"
        # A fresh private turn retains its own claim; the old session may be shared.
        original_scope = self.scope
        self.scope = replace(self.scope, session_id="private-reader")
        await self.seed_claim(scope=self.scope, call_id="private-claim", comment_id="7-21")
        await require_refresh_origin(self.database, self.scope, self.gitlab_grant, args, self.merge_request())
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "private"
            (await db.get(Session, "session")).active_turn = "reader"
            (await db.get(Turn, "reader")).session_id = "session"
        self.scope = original_scope
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, binding.effect_id())).resolution = None
        with self.assertRaises(ConnectorError) as refused:
            await require_refresh_origin(self.database, self.scope, self.gitlab_grant, args, self.merge_request())
        self.assertEqual(refused.exception.code, "unverified_origin")
        self.assertIs(refused.exception.dispatched, False)
        for change in (
            {"acknowledgement": None},
            {"acknowledgement": {"comment_id": "7-12"}},
            {"host_result": None},
            {"readbacks": [{**evidence.readbacks[0], "issue_id": "9-10"}]},
            {"manual": [{"decision": "confirmed"}]},
            {"binding": evidence.binding.model_copy(update={"operation": CLAIM_OPERATION})},
            {"binding": evidence.binding.model_copy(update={
                "scope": replace(self.root_scope, execution_context=ExecutionContext("shared", "web"))})},
            {"observations": [ConnectorObservation(outcome="unknown", basis="current_state",
                                                    observed_at="2026-12-16T00:00:00Z")]},
        ):
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, binding.effect_id())
                row.resolution = self.security.seal(evidence.model_copy(update=change).model_dump_json())
            with self.assertRaises(ConnectorError):
                await require_refresh_origin(self.database, self.scope, self.gitlab_grant, args, self.merge_request())
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, binding.effect_id())
            row.resolution = self.security.seal(evidence.model_dump_json())
        target, _ = claim_fence(self.youtrack_grant.id, ISSUE, "7-10")
        for field, altered in (
            ("target", target + "-substituted"),
            ("state", "settled"),
            ("intent", CLAIM_OPERATION),
            ("effect", "publish"),
            ("digests", json.dumps([{"effect": "write", "digest": "0" * 64}])),
            ("turn_id", "reader"),
            ("session_id", "private-reader"),
            ("actor_id", "other"),
        ):
            async with self.database.sessions.begin() as db:
                fence = await db.get(TargetClaim, target)
                original = getattr(fence, field)
                setattr(fence, field, altered)
            with self.subTest(field=field):
                self.assertIsNone(await self.prove())
            async with self.database.sessions.begin() as db:
                fence = await db.get(TargetClaim, altered if field == "target" else target)
                setattr(fence, field, original)
        other_target, other_digest = claim_fence(self.youtrack_grant.id, ISSUE, "7-99")
        async with self.database.sessions.begin() as db:
            fence = await db.get(TargetClaim, target)
            original_digests = fence.digests
            fence.target = other_target
            fence.digests = json.dumps([{"effect": "write", "digest": other_digest}])
        self.assertIsNone(await self.prove())
        async with self.database.sessions.begin() as db:
            fence = await db.get(TargetClaim, other_target)
            fence.target, fence.digests = target, original_digests
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, binding.effect_id())
            row.resolution = self.security.seal(evidence.model_dump_json())
            row.created_at = "2026-12-15T00:00:00+00:00"
        self.assertIsNone(await self.prove())
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, binding.effect_id())
            row.created_at = "2026-12-16T00:00:03+00:00"
            row.state = "failed"
        self.assertIsNone(await self.prove())
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, binding.effect_id())
            row.state = "confirmed"
            db.add(Turn(id="child", session_id="session", actor_id="actor", model="test",
                        status="running", parent_turn="root", request_key="child",
                        request_fingerprint="child", prompt="child", workflow_id="child"))
        self.assertIsNone(await self.prove())
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "child")).status = "stopped"
            db.add(Session(id="delegated", owner_id="actor", model="test", visibility="private", surface="web"))
            await db.flush()
            (await db.get(Turn, "child")).session_id = "delegated"
            db.add(DelegatedSession(
                session_id="delegated", parent_session_id="session", parent_turn_id="root",
                initial_turn_id="child", actor_id="actor", tool_call_id="delegate", fingerprint="a" * 64,
                grants="[]", depth=1, name="child", avatar=0,
            ))
        self.assertEqual(await self.prove(), ISSUE_KEY)
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="child-write", session_id="delegated", turn_id="child", actor_id="actor",
                tool_name="write", arguments=self.security.seal("{}"), fingerprint="f" * 64, state="failed",
            ))
        self.assertIsNone(await self.prove())
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "child-write")).state = "not_dispatched"
        self.assertEqual(await self.prove(), ISSUE_KEY)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "root")).result_accepted = True
        self.assertIsNone(await self.prove())

    async def test_generated_branch_only_uses_its_own_turn_claim(self):
        await self.seed_claim()
        self.assertEqual(await claimed_issue_key(self.database, self.root_scope), ISSUE_KEY)
        self.assertIsNone(await claimed_issue_key(self.database, self.current_scope))
        changed = replace(self.root_scope, grants=self.live_grants)
        self.assertIsNone(await claimed_issue_key(self.database, changed))
        await self.seed_claim(call_id="other-claim", key="ABC-10")
        self.assertIsNone(await claimed_issue_key(self.database, self.root_scope))

    async def test_refresh_requires_exact_active_claim_and_original_commit(self):
        await self.seed_proof()
        mr = self.merge_request()
        args = {
            "project_id": PROJECT, "iid": IID, "mr_id": MR_ID, "source_branch": self.branch,
            "target_branch": "main", "source_sha": INITIAL, "target_sha": REPAIRED,
        }

        async def verify(**changes):
            await require_refresh_origin(self.database, self.scope, self.gitlab_grant, args, {**mr, **changes})

        with self.assertRaises(ConnectorError) as refused:
            await verify()
        self.assertEqual(refused.exception.code, "unverified_origin")
        self.assertIs(refused.exception.dispatched, False)
        await self.seed_claim(scope=self.scope)
        await verify()
        for changes in ({"description": ""}, {"id": MR_ID + 1}, {"sha": REPAIRED},
                        {"source_branch": "taskonaut/ABC-9-impostor"}, {"target_branch": "other"}):
            with self.subTest(changes=changes), self.assertRaises(ConnectorError):
                await verify(**changes)
        target, digest = claim_fence(self.youtrack_grant.id, ISSUE, "7-10")
        await self.database.target_claims.reserve_once(
            self.scope, target=target, intent="youtrack_issue_stop", effect="write", digest=digest,
        )
        with self.assertRaises(ConnectorError):
            await verify()

    def refresh_scope(self):
        grant = self.gitlab_grant
        goal = GoalContractSnapshot.model_validate({
            "session_id": self.scope.session_id, "generation": 1, "objective": "Finish the change.",
            "terms": {
                "version": 1, "allowed_targets": [f"grant:{grant.id}"], "allowed_effects": ["read", "write", "publish"],
                "deadline": None, "acceptance_phase": "source",
                "acceptance_policy": {"kind": "delivery", "grant_id": grant.id,
                                      "project_id": PROJECT, "target_branch": "main"},
            },
        })
        graph = GraphBinding(
            run_id=self.scope.turn_id, graph=GraphReference(id="delivery", revision=1),
            revision_digest="1" * 64, manifest_digest="2" * 64, policy_digest="3" * 64, node_id="refresh", visit=4,
        )
        return replace(self.scope, graph=graph, goal_contract=goal, goal_generation=1,
                       authority_id=self.database.graphs.root_authority_identity(self.scope.turn_id))

    async def test_refresh_only_in_reviewed_private_root_and_same_branch_fence(self):
        scope, grant = self.refresh_scope(), self.gitlab_grant
        args = {"project_id": PROJECT, "source_branch": self.branch, "target_branch": "main", "target_sha": REPAIRED}
        require_refresh_authority(scope, grant, args)
        with self.assertRaisesRegex(PermissionError, "deterministic host"):
            await self.service.execution.tool(scope, grant, REFRESH_OPERATION, args, ctx=object())
        for changed in (replace(scope, visibility="shared"), replace(scope, surface="slack"),
                        replace(scope, goal_contract=None), replace(scope, goal_generation=2),
                        replace(scope, authority_id="4" * 64), replace(scope, acceptance_review_id="review"),
                        replace(scope, graph=scope.graph.model_copy(update={"invocation_id": "5" * 64}))):
            with self.assertRaises(PermissionError):
                require_refresh_authority(changed, grant, args)
        for overrides in ({"target_branch": "other"}, {"project_id": "123"}):
            with self.assertRaises(PermissionError):
                require_refresh_authority(scope, grant, {**args, **overrides})
        self.assertEqual(
            connector_claim_target(REFRESH_OPERATION, args, grant_id=grant.id, provider="gitlab"),
            connector_claim_target("gitlab_create_commit", {"project_id": PROJECT, "branch": self.branch},
                                   grant_id=grant.id, provider="gitlab"),
        )

    async def test_refresh_continues_history_only_with_ordered_parents_and_own_ack(self):
        scope, grant = self.refresh_scope(), self.gitlab_grant
        await self.seed_proof()
        await self.seed_claim(scope=scope)
        binding = self.binding(REFRESH_OPERATION, grant.id, scope=scope,
                               run_id=scope.root_run_id, call_id=f"visit_{scope.graph.visit}")
        args = {
            "project_id": PROJECT, "iid": IID, "mr_id": MR_ID, "source_branch": self.branch,
            "target_branch": "main", "source_sha": INITIAL, "target_sha": "d" * 40,
        }
        name = scoped_operation_name("gitlab", grant.id, REFRESH_OPERATION)
        fingerprint = hashlib.sha256(f"{name}:{json.dumps(args, sort_keys=True)}".encode()).hexdigest()
        desired = {**args, "sha": REPAIRED, "tree_sha": "e" * 40}
        result = {**desired, "target_current": True, "project_path": "group/project",
                  "parent_ids": [INITIAL, args["target_sha"]]}
        evidence = self.evidence(
            binding, dispatch={"method": "POST", "path": "/group/project.git/git-receive-pack",
                               "before": args, "payload": desired, "desired": desired},
            acknowledgement=desired, readback=result, host_value=result,
        )
        await self.seed_evidence(evidence=evidence, arguments=json.dumps(args), fingerprint=fingerprint)
        mr = self.merge_request(sha=REPAIRED)
        self.assertEqual(await self.prove(mr), ISSUE_KEY)
        reversed_parents = {**result, "parent_ids": list(reversed(result["parent_ids"]))}
        for change in ({"acknowledgement": None}, {"host_result": None},
                       {"readbacks": [reversed_parents], "host_result": {"value": reversed_parents}}):
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, binding.effect_id())
                row.resolution = self.security.seal(evidence.model_copy(update=change).model_dump_json())
            self.assertIsNone(await self.prove(mr))

    async def test_proves_original_issue_with_different_current_grant_set(self):
        await self.seed_proof()
        self.assertEqual(len(self.live_grants), 9)
        self.assertEqual(len(self.original_grants), 3)
        self.assertEqual(await self.prove(), ISSUE_KEY)

    async def test_merge_request_confirmed_timestamp_advancement(self):
        cases = (
            ("advanced", {}, {"updated_at": "2026-12-16T00:00:02Z"}, {}, ISSUE_KEY),
            ("same instant with offset", {}, {"updated_at": "2026-12-16T01:00:00+01:00"}, {}, ISSUE_KEY),
            ("regressed", {}, {"updated_at": "2026-12-15T23:59:59Z"}, {}, None),
            ("malformed acknowledgement", {"updated_at": "bad"}, {"updated_at": "2026-12-16T00:00:02Z"}, {}, None),
            ("malformed readback", {}, {"updated_at": "bad"}, {}, None),
            ("naive acknowledgement", {"updated_at": "2026-12-16T00:00:00"}, {"updated_at": "2026-12-16T00:00:02Z"}, {}, None),
            ("naive readback", {}, {"updated_at": "2026-12-16T00:00:02"}, {}, None),
            ("field divergence", {}, {"updated_at": "2026-12-16T00:00:02Z", "title": "Changed"}, {}, None),
            ("identity divergence", {}, {"updated_at": "2026-12-16T00:00:02Z", "id": MR_ID + 1}, {}, None),
            ("host timestamp mismatch", {}, {"updated_at": "2026-12-16T00:00:02Z"},
             {"updated_at": "2026-12-16T00:00:00Z"}, None),
            ("host field mismatch", {}, {"updated_at": "2026-12-16T00:00:02Z"}, {"title": "Changed"}, None),
        )
        for name, ack, readback, host, expected in cases:
            with self.subTest(name=name):
                await self.configure()
                await self.seed_claim()
                await self.seed_commit(call_id="call-initial-commit")
                await self.seed_merge_request(
                    ack_changes=ack, readback_changes=readback, host_changes=host,
                )
                self.assertEqual(await self.prove(), expected)

    async def test_allows_current_turn_repair_only_with_same_confirmed_issue(self):
        await self.seed_proof()
        await self.seed_claim(
            scope=self.current_scope, call_id="claim-reader", key=ISSUE_KEY,
        )
        await self.seed_commit(
            scope=self.current_scope, call_id="repair-reader",
            commit_id=REPAIRED, parent=INITIAL, creates_branch=False,
        )
        self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)), ISSUE_KEY)

        await self.configure()
        await self.seed_proof()
        await self.seed_claim(
            scope=self.current_scope, call_id="claim-reader", key="ABC-10",
        )
        await self.seed_commit(
            scope=self.current_scope, call_id="repair-reader",
            commit_id=REPAIRED, parent=INITIAL, creates_branch=False,
        )
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

        # Same issue identifiers through a different tracker grant are refused.
        await self.configure()
        await self.seed_proof()
        other_tracker = next(g for g in self.extra_grants if g.kind == "youtrack")
        await self.seed_claim(
            scope=self.current_scope, call_id="claim-reader", key=ISSUE_KEY,
            grant=other_tracker,
        )
        await self.seed_commit(
            scope=self.current_scope, call_id="repair-reader",
            commit_id=REPAIRED, parent=INITIAL, creates_branch=False,
        )
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

    async def test_owner_can_prove_private_publication_after_sharing_original_chat(self):
        await self.seed_proof()
        async with self.database.sessions.begin() as db:
            original = await db.get(Session, "session")
            original.visibility = "shared"
            original.active_turn = None
            original.status = "idle"
            db.add(Session(id="private-reader", owner_id="actor", model="test",
                           visibility="private", surface="web", status="running", active_turn="reader"))
            await db.flush()
            (await db.get(Turn, "reader")).session_id = "private-reader"
        self.scope = replace(self.scope, session_id="private-reader")
        self.assertEqual(await self.prove(), ISSUE_KEY)
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "private-reader")).visibility = "shared"
        self.assertIsNone(await self.prove())
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "private-reader")).visibility = "private"
            (await db.get(Session, "session")).owner_id = "other"
        self.assertIsNone(await self.prove())

    async def test_requires_effective_private_authority_for_scope_and_effects(self):
        await self.configure()
        await self.seed_proof()
        self.scope.execution_context = ExecutionContext("shared", "web")
        self.assertIsNone(await self.prove())

        async def mutate_effect(call_id, operation, grant_id):
            row_id = self.binding(
                operation, grant_id, call_id=call_id,
            ).effect_id()
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, row_id)
                evidence = ConnectorEvidence.model_validate_json(self.security.unseal(row.resolution))
                evidence.binding.scope.execution_context = ExecutionContext("shared", "web")
                row.resolution = self.security.seal(evidence.model_dump_json())

        for call_id, operation, grant_id in (
            ("claim-root", CLAIM_OPERATION, self.youtrack_grant.id),
            ("call-initial-commit", "gitlab_create_commit", self.gitlab_grant.id),
            ("call-merge-request", "gitlab_create_merge_request", self.gitlab_grant.id),
        ):
            with self.subTest(effect=operation):
                await self.configure()
                await self.seed_proof()
                await mutate_effect(call_id, operation, grant_id)
                self.assertIsNone(await self.prove())

    async def test_current_turn_model_tool_repair_without_host_result(self):
        async def seed_repair(**kwargs):
            await self.configure()
            await self.seed_proof()
            await self.seed_claim(scope=self.current_scope, call_id="claim-reader")
            options = {
                "call_id": "repair-reader", "commit_id": REPAIRED,
                "parent": INITIAL, "creates_branch": False,
                "with_host": False, "sealed_request": True, **kwargs,
            }
            await self.seed_commit(scope=self.current_scope, **options)

        await seed_repair()
        self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)), ISSUE_KEY)

        await seed_repair(fingerprint="0" * 64)
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

        await seed_repair(branch="taskonaut/other-branch")
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

        await seed_repair(run_id="reader:visit:1", call_id="visit_1")
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

        await seed_repair()
        repair_id = self.binding(
            "gitlab_create_commit", self.gitlab_grant.id,
            scope=self.current_scope, call_id="repair-reader",
        ).effect_id()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, repair_id)
            row.arguments = self.security.seal(json.dumps({
                "project_id": PROJECT, "start_sha": INITIAL,
                "commit_message": "Tampered change", "branch": self.branch,
                "actions": [{"action": "create", "file_path": "probe.txt", "content": "changed\n"}],
            }, sort_keys=True))
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

    async def test_grouped_model_repair_requires_materialized_revision_and_retained_digest(self):
        file = {"file_path": "probe.txt", "action": "update"}
        edits = [{**file, "replace_exact": {"anchor": word, "replacement": word.upper()}}
                 for word in ("one", "two")]
        sent = {**file, "last_commit_id": BASE, "content": "ONE TWO\n"}
        for supplied, action, accepted in (
            (None, sent, True), (BASE, sent, True), (INITIAL, sent, False),
            (None, {**file, "content": sent["content"]}, False),
            (BASE, {**sent, "content": "unrelated"}, False),
        ):
            with self.subTest(supplied=supplied, action=action):
                await self.configure()
                await self.seed_proof()
                await self.seed_claim(scope=self.current_scope, call_id="claim-reader")
                await self.seed_commit(
                    scope=self.current_scope, commit_id=REPAIRED, parent=INITIAL,
                    creates_branch=False, with_host=False, sealed_request=True,
                    requested=[{**edit, "last_commit_id": supplied} for edit in edits],
                    sent=[action], expected_content=sent["content"],
                )
                self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)),
                                 ISSUE_KEY if accepted else None)

    async def test_grouped_model_repair_understands_verified_range_edits(self):
        before = "one\ntwo\n"
        selected = "one\n"
        range_action = {
            "action": "update", "file_path": "probe.txt",
            "replace_exact": {
                "start_line": 1, "end_line": 1,
                "range_sha256": hashlib.sha256(selected.encode()).hexdigest(),
                "file_sha256": hashlib.sha256(before.encode()).hexdigest(),
                "replacement": "ONE\n",
            },
        }
        sent = {"action": "update", "file_path": "probe.txt", "last_commit_id": BASE, "content": "ONE\ntwo\n"}
        for supplied, accepted in ((range_action, True),
                                   ({**range_action, "last_commit_id": INITIAL}, False),
                                   ({**range_action, "last_commit_id": BASE}, True)):
            with self.subTest(supplied=supplied):
                await self.configure()
                await self.seed_proof()
                await self.seed_claim(scope=self.current_scope, call_id="claim-reader")
                await self.seed_commit(
                    scope=self.current_scope, commit_id=REPAIRED, parent=INITIAL,
                    creates_branch=False, with_host=False, sealed_request=True,
                    requested=[supplied], sent=[sent], expected_content=sent["content"],
                )
                self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)),
                                 ISSUE_KEY if accepted else None)

    async def test_proves_prior_same_session_repair(self):
        await self.seed_proof()
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="sibling", session_id="session", actor_id="actor", model="test",
                status="completed", result_accepted=True, result_fingerprint="sibling",
                request_key="sibling", request_fingerprint="sibling", prompt="sibling",
                workflow_id="sibling",
            ))
        sibling_scope = replace(self.root_scope, turn_id="sibling")
        await self.seed_claim(scope=sibling_scope, call_id="claim-sibling")
        await self.seed_commit(
            scope=sibling_scope, call_id="repair-sibling",
            commit_id=REPAIRED, parent=INITIAL, creates_branch=False,
        )
        self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)), ISSUE_KEY)

    async def test_prior_repairs_in_private_sessions_and_refusals(self):
        async def historical(name, parent, commit, *, issue=ISSUE, branch=None,
                             status="completed", with_claim=True, with_host=False):
            scope = replace(self.root_scope, session_id=f"session-{name}", turn_id=name)
            async with self.database.sessions.begin() as db:
                db.add(Session(id=scope.session_id, owner_id="actor", model="test",
                               visibility="private", surface="web", status="idle"))
                await db.flush()
                db.add(Turn(id=name, session_id=scope.session_id, actor_id="actor",
                            model="test", status=status, parent_turn=None,
                            request_key=name, request_fingerprint=name, prompt=name,
                            workflow_id=name))
            if with_claim:
                await self.seed_claim(scope=scope, issue=issue)
            await self.seed_commit(scope=scope, commit_id=commit, parent=parent,
                                   branch=branch, creates_branch=False,
                                   with_host=with_host, sealed_request=not with_host)

        await self.seed_proof()
        await historical("first", INITIAL, REPAIRED)
        await historical("second", REPAIRED, "d" * 40, status="blocked")
        await self.seed_claim(scope=self.current_scope)
        await self.seed_commit(scope=self.current_scope, commit_id="e" * 40,
                               parent="d" * 40, creates_branch=False)
        self.assertEqual(await self.prove(self.merge_request(sha="e" * 40)), ISSUE_KEY)
        self.transport.merge_request = self.merge_request(sha="e" * 40)
        result = await self.service.execution.tool(
            self.scope, self.gitlab_grant, "gitlab_merge_request",
            {"project_id": PROJECT, "iid": IID, "require_repair_branch": True},
            ctx=SimpleNamespace(deps=self.scope, run_id="run", tool_call_id="call",
                                metadata={"taskonaut_input_id": "reader"}),
        )
        self.assertEqual(result["published_issue_key"], ISSUE_KEY)
        with patch("taskonaut.integrations.gitlab_issue_proof._HISTORY_LIMIT", 1):
            self.assertIsNone(await self.prove(self.merge_request(sha="e" * 40)))
        with patch("taskonaut.integrations.gitlab_issue_proof._COMMIT_LIMIT", 1):
            self.assertIsNone(await self.prove(self.merge_request(sha="e" * 40)))
        await historical("unrelated", INITIAL, "f" * 40, issue="9-10")
        self.assertEqual(await self.prove(self.merge_request(sha="e" * 40)), ISSUE_KEY)
        await historical("sibling", INITIAL, "1" * 40)
        self.assertIsNone(await self.prove(self.merge_request(sha="e" * 40)))

        await self.configure()
        await self.seed_proof()
        await historical("missing-claim", INITIAL, REPAIRED, with_claim=False)
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

        await self.configure()
        await self.seed_proof()
        await historical("wrong-issue", INITIAL, REPAIRED, issue="9-10")
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

        await self.configure()
        await self.seed_proof()
        await historical("gap", "f" * 40, REPAIRED)
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

    async def test_terminal_repairs_with_claim_before_mr_settlement(self):
        for status in ("completed", "blocked", "resumed", "stopped", "failed", "running"):
            with self.subTest(status=status):
                await self.configure()
                await self.seed_proof()
                scope = replace(self.root_scope, turn_id="prior")
                async with self.database.sessions.begin() as db:
                    db.add(Turn(id="prior", session_id="session", actor_id="actor", model="test",
                                status=status, request_key="prior", request_fingerprint="prior",
                                prompt="prior", workflow_id="prior"))
                await self.seed_claim(scope=scope)
                await self.seed_commit(scope=scope, commit_id=REPAIRED, parent=INITIAL,
                                       creates_branch=False)
                claim_id = self.binding(CLAIM_OPERATION, self.youtrack_grant.id, scope=scope,
                                        call_id="claim-prior").effect_id()
                commit_id = self.binding(
                    "gitlab_create_commit", self.gitlab_grant.id, scope=scope,
                    call_id=f"commit-prior-{REPAIRED[:4]}",
                ).effect_id()
                async with self.database.sessions.begin() as db:
                    claim = await db.get(Effect, claim_id)
                    claim.created_at = claim.settled_at = "2026-12-15T23:59:58+00:00"
                    commit = await db.get(Effect, commit_id)
                    commit.created_at = commit.settled_at = "2026-12-16T00:00:01+00:00"
                self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)),
                                 None if status == "running" else ISSUE_KEY)
                async with self.database.sessions.begin() as db:
                    (await db.get(Effect, commit_id)).settled_at = "2026-12-15T23:59:59+00:00"
                self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

    async def test_history_claim_queries_are_bounded_and_ignore_unrelated_invalid_claims(self):
        await self.seed_proof()

        async def add_turn(name, *, issue=ISSUE, with_host=True, parent=None, commit=None,
                           branch=None):
            scope = replace(self.root_scope, turn_id=name)
            async with self.database.sessions.begin() as db:
                db.add(Turn(id=name, session_id="session", actor_id="actor", model="test",
                            status="completed", request_key=name, request_fingerprint=name,
                            prompt="not read by history lookup", workflow_id=name))
            await self.seed_claim(scope=scope, issue=issue, with_host=with_host)
            if commit:
                await self.seed_commit(scope=scope, parent=parent, commit_id=commit,
                                       branch=branch, creates_branch=False)
            return scope

        async def measured(head):
            statements = []
            def record(conn, cursor, statement, parameters, context, executemany):
                if statement.lstrip().upper().startswith("SELECT"):
                    statements.append(statement)
            event.listen(self.database.engine.sync_engine, "before_cursor_execute", record)
            try:
                result = await self.prove(self.merge_request(sha=head))
            finally:
                event.remove(self.database.engine.sync_engine, "before_cursor_execute", record)
            history = [s for s in statements if "JOIN taskonaut_turns" in s
                       and "JOIN taskonaut_sessions" in s]
            self.assertEqual(len(history), 1)
            self.assertNotIn("taskonaut_turns.prompt", history[0])
            self.assertNotIn("taskonaut_turns.conversation", history[0])
            self.assertNotIn("taskonaut_effects.arguments", history[0])
            self.assertNotIn("taskonaut_messages", "\n".join(statements))
            return result, len(statements)

        await add_turn("prior-1", parent=INITIAL, commit=REPAIRED)
        result, count = await measured(REPAIRED)
        self.assertEqual(result, ISSUE_KEY)
        await add_turn("prior-2", parent=REPAIRED, commit="d" * 40)
        await add_turn("prior-3", parent="d" * 40, commit="e" * 40)
        for index in range(5):
            await add_turn(f"unrelated-{index}", issue=f"9-{20 + index}", with_host=False,
                           parent=INITIAL, commit="f" * 40, branch="taskonaut/unrelated")
        unrelated = replace(self.root_scope, turn_id="unrelated-0")
        unrelated_id = self.binding(CLAIM_OPERATION, self.youtrack_grant.id, scope=unrelated,
                                    call_id="claim-unrelated-0").effect_id()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, unrelated_id)
            raw = json.loads(self.security.unseal(row.resolution))
            raw["phase"] = "invalid"
            row.resolution = self.security.seal(json.dumps(raw))
        result, expanded_count = await measured("e" * 40)
        self.assertEqual((result, expanded_count), (ISSUE_KEY, count))

        await add_turn("invalid-matching", with_host=False, parent=INITIAL, commit="f" * 40,
                       branch="taskonaut/unrelated")
        self.assertIsNone(await self.prove(self.merge_request(sha="e" * 40)))

        await self.configure()
        await self.seed_proof()
        conflicting = await add_turn("conflicting", with_host=False, parent=INITIAL,
                                     commit="f" * 40, branch="taskonaut/unrelated")
        conflicting_id = self.binding(CLAIM_OPERATION, self.youtrack_grant.id, scope=conflicting,
                                      call_id="claim-conflicting").effect_id()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, conflicting_id)
            raw = json.loads(self.security.unseal(row.resolution))
            raw["readbacks"][-1]["issue_id"] = "9-20"
            row.resolution = self.security.seal(json.dumps(raw))
        self.assertIsNone(await self.prove())

        await self.configure()
        await self.seed_proof()
        scope = await add_turn("ambiguous", parent=INITIAL, commit=REPAIRED)
        other_tracker = next(g for g in self.extra_grants if g.kind == "youtrack")
        await self.seed_claim(scope=scope, grant=other_tracker, call_id="alternate-claim")
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

    async def test_refuses_missing_or_ambiguous_evidence(self):
        for name in ("missing claim", "missing commit", "missing mr",
                     "missing initial host", "missing mr host"):
            with self.subTest(name=name):
                await self.configure()
                if name == "missing claim":
                    await self.seed_commit(call_id="call-initial-commit")
                    await self.seed_merge_request()
                elif name == "missing commit":
                    await self.seed_claim()
                    await self.seed_merge_request()
                elif name == "missing mr":
                    await self.seed_claim()
                    await self.seed_commit(call_id="call-initial-commit")
                else:
                    await self.seed_proof(
                        initial_host=name != "missing initial host",
                        mr_host=name != "missing mr host",
                    )
                self.assertIsNone(await self.prove())

        await self.configure()
        await self.seed_proof()
        await self.seed_claim(call_id="claim-second")
        self.assertIsNone(await self.prove())

        await self.configure()
        await self.seed_proof()
        await self.seed_merge_request(call_id="call-merge-request-second")
        self.assertIsNone(await self.prove())

    async def test_refuses_root_grant_identity_or_root_state_changes(self):
        await self.configure()
        await self.seed_proof()
        async with self.database.sessions.begin() as db:
            await db.execute(
                Connection.__table__.update().where(Connection.id == "git-grant").values(revision=2),
            )
        self.assertIsNone(await self.prove())

        await self.configure()
        await self.seed_proof()
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "root")).result_accepted = False
        self.assertIsNone(await self.prove())

        await self.configure()
        await self.seed_proof()
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "shared"
        self.assertIsNone(await self.prove())

    async def test_refuses_altered_observed_identity_or_head(self):
        await self.seed_proof()
        self.assertIsNone(await self.prove(self.merge_request(id=MR_ID + 1)))
        self.assertIsNone(await self.prove(self.merge_request(target_project_id=77)))
        self.assertIsNone(await self.prove(self.merge_request(sha="d" * 40)))
        self.assertIsNone(await self.prove(self.merge_request(description="")))
        self.assertIsNone(await self.prove(self.merge_request(
            description=self.description.replace("/#session", "/#other"),
        )))

    async def test_linear_repair_chain_and_branching_refusal(self):
        await self.seed_proof()
        repair_scope = self.root_scope
        await self.seed_commit(
            scope=repair_scope, call_id="repair-root",
            commit_id=REPAIRED, parent=INITIAL, creates_branch=False,
        )
        self.assertEqual(await self.prove(self.merge_request(sha=REPAIRED)), ISSUE_KEY)

        await self.configure()
        await self.seed_proof()
        await self.seed_commit(
            scope=repair_scope, call_id="repair-a",
            commit_id=REPAIRED, parent=INITIAL, creates_branch=False,
        )
        await self.seed_commit(
            scope=repair_scope, call_id="repair-b",
            commit_id="d" * 40, parent=INITIAL, creates_branch=False,
        )
        self.assertIsNone(await self.prove(self.merge_request(sha=REPAIRED)))

    async def test_native_read_projects_key_and_strips_provider_spoofing(self):
        await self.seed_proof()
        self.transport.merge_request = self.merge_request(
            branch_issue_key="FOREIGN-1", published_issue_key="FOREIGN-2",
        )

        def context():
            return SimpleNamespace(
                deps=self.scope, run_id="run", tool_call_id="call",
                metadata={"taskonaut_input_id": "reader"},
            )

        result = await self.service.execution.tool(
            self.scope, self.gitlab_grant, "gitlab_merge_request",
            {"project_id": PROJECT, "iid": IID, "require_repair_branch": True}, ctx=context(),
        )
        self.assertIsNone(result["branch_issue_key"])
        self.assertEqual(result["published_issue_key"], ISSUE_KEY)
        self.assertEqual(self.transport.calls, [("GET", f"/projects/{PROJECT}/merge_requests/{IID}")])

        plain = await self.service.execution.tool(
            self.scope, self.gitlab_grant, "gitlab_merge_request",
            {"project_id": PROJECT, "iid": IID}, ctx=context(),
        )
        self.assertNotIn("branch_issue_key", plain)
        self.assertNotIn("published_issue_key", plain)

        # A parseable branch key still returns a consistent nullable field.
        self.transport.merge_request = self.merge_request(
            source_branch="taskonaut/ABC-9-fix-0123456789abcdef",
        )
        keyed = await self.service.execution.tool(
            self.scope, self.gitlab_grant, "gitlab_merge_request",
            {"project_id": PROJECT, "iid": IID, "require_repair_branch": True}, ctx=context(),
        )
        self.assertEqual(keyed["branch_issue_key"], "ABC-9")
        self.assertIsNone(keyed["published_issue_key"])


if __name__ == "__main__":
    unittest.main()
