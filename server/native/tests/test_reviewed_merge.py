"""Reviewed delivery through the real connector dispatch and evidence runtime.

Only the GitLab and API HTTP transports are synthetic. Submission admission,
reviewer authorization, the pinned Git read, the host continuation proof, the
canonical API adapter, connector dispatch, EffectReceipts/ConnectorEffect and
settlement are the production implementations.
"""

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import httpx2
from app import api_operations
from app.api_operations import API, APIResult
from app.connector_errors import ConnectorError
from app.connectors import SCOPED_ADAPTERS
from app.integrations.gitlab import GitLab
from app.spend import gateway_scope
from cryptography.fernet import Fernet
from fastapi import HTTPException
from native.tests.asyncio_debug import configure_loop_debug
from pydantic import SecretStr, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage
from sqlalchemy import select

from taskonaut.acceptance_contracts import (
    DeliveryAcceptancePolicy,
    DeliveryCandidatePin,
    DeliverySubject,
    ExternalApprover,
    ExternalDecisionPolicy,
    ReviewJudgment,
    StructuredReviewPolicy,
)
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceRecord
from taskonaut.acceptance_review import AcceptanceReviewSelection
from taskonaut.acceptance_service import REVIEW_QUESTIONS, ReviewOpinion, identity
from taskonaut.acceptance_tools import AcceptanceCapability
from taskonaut.contracts import Grant, NewMessage, RunScope
from taskonaut.database import Database
from taskonaut.delegation import DelegationService
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalReceipt, GoalTurn
from taskonaut.inference_budget import InferenceBudget, RouteTariff
from taskonaut.inference_routes import DecisionBound, InferenceRoute
from taskonaut.models import Base, Connection, ProductTurnAuthority, Session, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_connector_execution import CanonicalConnectorExecution
from taskonaut.product_identity import ProductGrant
from taskonaut.product_inference import ProductInferenceRequest, ProductInferenceService
from taskonaut.security import Security
from taskonaut.settings import Settings

HEAD = "a" * 40
NEW = "d" * 40
MERGE = "b" * 40
BLOB = "c" * 40
SOURCE_BRANCH = "taskonaut/abc"
TARGET_BRANCH = "develop"
PIPELINE_SOURCE = "merge_request_event"
HEAD_PIPELINE_REF = "refs/merge-requests/7/head"
FILE_PATH = "src/app.py"
FILE_TEXT = "def deliver():\n    return 'reviewed'\n"
FILE_BYTES = FILE_TEXT.encode()
UPDATED = "2026-12-02T00:00:00+00:00"
API_GRANT = "grant-api"
STAND_PREFIX = "/delivery/stand"
STAND_BASE_URL = "https://stand.example"
# The same fingerprint the canonical API grant recomputes from its target.
STAND_TARGET = hashlib.sha256(
    json.dumps({"base_url": STAND_BASE_URL}, sort_keys=True).encode()
).hexdigest()
STAND_RESULT = {"status": "green", "revision": 7}
STAND_RESULT_SHA = hashlib.sha256(
    json.dumps(STAND_RESULT, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
).hexdigest()


class SyntheticGitLab:
    """Only the HTTP transport: state, payloads and one write count."""

    def __init__(self):
        self.state = "opened"
        self.merge_calls = 0
        self.merge_sha = MERGE
        self.squash_sha = None
        self.fast_forward = False
        self.lose_put_response = False
        self.source_branch_gone = False
        self.source_head = HEAD
        self.mr_sha = HEAD
        self.observed_sha = HEAD
        self.pipeline_id = 11
        self.allow_failure = False
        self.extra_job_status = "success"
        self.jobs_reads = 0
        self.on_jobs_read = None
        self.branch_protected = True
        self.observed_pipeline_id = 11
        self.pipeline_ref = HEAD_PIPELINE_REF
        self.observed_pipeline_ref = HEAD_PIPELINE_REF
        self.observed_pipeline_source = PIPELINE_SOURCE
        self.job_status = "success"
        self.notes: list[dict] = []
        self.notes_sequence = None
        self.notes_error = None
        self.on_notes_read = None
        self.note_reads = 0
        self.discussion_pages = {1: ([], "")}
        self.discussion_error = None
        self.user_calls = 0
        self.user_fail_at = None
        self.machine = {"id": 99, "username": "taskonaut-machine", "state": "active", "locked": False}
        self.tokens = {"approver-token": 42}
        self.humans = {
            42: {"id": 42, "username": "reviewer", "state": "active", "locked": False},
            43: {"id": 43, "username": "stranger", "state": "active", "locked": False},
        }
        self.mr_diff_base = NEW
        self.target_head = NEW
        self.override_jobs = None
        self.base_pipeline_id = 21
        self.base_pipeline_status = "success"
        self.base_pipeline_updated = "2026-12-01T01:00:00+00:00"
        self.base_jobs: list[dict] = []
        self.base_triggers: list[dict] = []
        self.job_details: dict[int, dict] = {}
        self.job_artifacts: dict[int, bytes] = {}
        self.requests: list[tuple[str, str, dict]] = []

    def merge_request(self) -> dict:
        value = {
            "id": 70, "iid": 7, "project_id": 1, "source_project_id": 1, "target_project_id": 1,
            "state": self.state, "source_branch": SOURCE_BRANCH, "target_branch": TARGET_BRANCH,
            "draft": False,
            "sha": self.mr_sha if self.state == "opened" or self.squash_sha or self.fast_forward else MERGE,
            "merge_commit_sha": None if self.state == "opened" else self.merge_sha,
            "squash_commit_sha": None if self.state == "opened" else self.squash_sha,
            "squash": self.squash_sha is not None,
            "title": "Reviewed delivery", "description": "",
            "updated_at": UPDATED, "web_url": "https://gitlab.example/p/-/merge_requests/7",
            "merged_at": UPDATED if self.state == "merged" else None,
            "diff_refs": {"head_sha": self.mr_sha, "base_sha": self.mr_diff_base},
            "head_pipeline": {
                "id": self.pipeline_id, "sha": self.mr_sha, "ref": self.pipeline_ref, "source": PIPELINE_SOURCE,
                "status": "success",
            },
        }
        return value

    def pipeline(self) -> dict:
        return {
            "id": self.observed_pipeline_id, "project_id": 1, "sha": self.observed_sha, "ref": self.observed_pipeline_ref,
            "source": self.observed_pipeline_source, "status": "success",
            "web_url": f"https://gitlab.example/p/{self.observed_pipeline_id}", "updated_at": UPDATED,
        }

    def jobs(self) -> list[dict]:
        self.jobs_reads += 1
        if self.on_jobs_read is not None:
            self.on_jobs_read(self.jobs_reads)
        if self.override_jobs is not None:
            return [dict(row) for row in self.override_jobs]
        identity = {"id": self.observed_pipeline_id, "project_id": 1, "sha": self.observed_sha, "ref": self.observed_pipeline_ref}
        return [
            {"id": 1, "name": "test", "stage": "test", "status": self.job_status,
             "allow_failure": self.allow_failure,
             "pipeline": identity, "started_at": UPDATED, "finished_at": UPDATED, "retried": False},
            {"id": 2, "name": "extra", "stage": "test", "status": self.extra_job_status,
             "allow_failure": self.allow_failure,
             "pipeline": identity, "started_at": UPDATED, "finished_at": UPDATED, "retried": False},
        ]

    def base_pipeline(self) -> dict:
        return {
            "id": self.base_pipeline_id, "project_id": 1, "sha": self.target_head,
            "ref": TARGET_BRANCH, "source": "push", "status": self.base_pipeline_status,
            "web_url": f"https://gitlab.example/p/{self.base_pipeline_id}",
            "updated_at": self.base_pipeline_updated,
        }

    def configure_unchanged_advisory_failure(self, *, missing_baseline=False) -> None:
        self.allow_failure = True
        artifact = json.dumps([{
            "fingerprint": "fp-1", "check_name": "test", "description": "existing", "severity": "major",
        }], sort_keys=True).encode()
        current = {
            "id": 1, "name": "test", "stage": "test", "status": "failed", "allow_failure": True,
            "pipeline": {"id": self.observed_pipeline_id, "project_id": 1, "sha": self.observed_sha,
                         "ref": self.observed_pipeline_ref},
            "started_at": UPDATED, "finished_at": UPDATED,
        }
        base = {
            "id": 2, "name": "test", "stage": "test", "status": "failed", "allow_failure": True,
            "pipeline": {"id": self.base_pipeline_id, "project_id": 1, "sha": self.target_head,
                         "ref": TARGET_BRANCH},
            "started_at": "2026-12-01T00:00:00+00:00", "finished_at": "2026-12-01T00:01:00+00:00",
        }
        self.override_jobs = [current]
        self.base_jobs = [] if missing_baseline else [base]
        self.job_details = {
            1: {**current, "artifacts": [{"file_type": "codequality", "size": len(artifact)}]},
        }
        self.job_artifacts = {1: artifact}
        if not missing_baseline:
            self.job_details[2] = {**base, "artifacts": [{"file_type": "codequality", "size": len(artifact)}]}
            self.job_artifacts[2] = artifact

    async def request(self, method, path, *, params=None, json=None, raw=False, max_bytes=0,
                      credentials=None):
        from urllib.parse import unquote

        decoded = unquote(path)
        self.requests.append((method, decoded, dict(params or {})))
        if method == "GET" and decoded == "/projects/1":
            return {"id": 1, "merge_method": "ff" if self.fast_forward else "merge"}, ""
        if method == "GET" and decoded == "/projects/1/merge_requests/7":
            return self.merge_request(), ""
        if method == "GET" and decoded == "/projects/1/repository/branches/develop":
            return {"name": TARGET_BRANCH, "protected": self.branch_protected,
                    "commit": {"id": self.target_head}}, ""
        if method == "GET" and decoded == f"/projects/1/repository/commits/{SOURCE_BRANCH}":
            if self.source_branch_gone:
                raise ConnectorError("synthetic missing source branch", status_code=404, dispatched=False)
            return {"id": self.source_head}, ""
        if method == "GET" and decoded == f"/projects/1/repository/commits/{TARGET_BRANCH}":
            return {"id": self.target_head}, ""
        if method == "GET" and decoded == "/projects/1/pipelines":
            if params is not None and (params.get("sha"), params.get("ref"), params.get("source")) == (
                self.target_head, TARGET_BRANCH, "push",
            ):
                return ([self.base_pipeline()] if self.base_pipeline_status != "missing" else []), ""
            assert params is not None and (params.get("sha"), params.get("ref"), params.get("source")) == (
                self.observed_sha, self.observed_pipeline_ref, self.observed_pipeline_source,
            )
            return [self.pipeline()], ""
        if method == "GET" and decoded == f"/projects/1/pipelines/{self.base_pipeline_id}":
            return self.base_pipeline(), ""
        if method == "GET" and decoded == f"/projects/1/pipelines/{self.base_pipeline_id}/jobs":
            return list(self.base_jobs), ""
        if method == "GET" and decoded == f"/projects/1/pipelines/{self.base_pipeline_id}/trigger_jobs":
            return list(self.base_triggers), ""
        if method == "GET" and decoded == f"/projects/1/pipelines/{self.observed_pipeline_id}":
            return self.pipeline(), ""
        if method == "GET" and decoded == f"/projects/1/pipelines/{self.observed_pipeline_id}/jobs":
            return self.jobs(), ""
        if method == "GET" and decoded == f"/projects/1/pipelines/{self.observed_pipeline_id}/trigger_jobs":
            return [], ""
        if method == "GET" and decoded.startswith("/projects/1/jobs/"):
            rest = decoded.removeprefix("/projects/1/jobs/")
            if rest.endswith("/artifacts"):
                job_id = int(rest.split("/", 1)[0])
                return self.job_artifacts[job_id], ""
            job_id = int(rest)
            return self.job_details[job_id], ""
        if method == "GET" and decoded == "/projects/1/merge_requests/7/notes":
            self.note_reads += 1
            if self.notes_error is not None:
                raise self.notes_error
            notes = self.notes
            if self.notes_sequence is not None:
                notes = self.notes_sequence.pop(0) if self.notes_sequence else []
            if self.on_notes_read is not None:
                self.on_notes_read()
            return notes, ""
        if method == "GET" and decoded == "/projects/1/merge_requests/7/discussions":
            if self.discussion_error is not None:
                raise self.discussion_error
            return self.discussion_pages[(params or {})["page"]]
        if method == "GET" and decoded == "/user":
            self.user_calls += 1
            if self.user_fail_at == self.user_calls:
                raise ConnectorError("synthetic transient user", status_code=503, dispatched=True)
            token = credentials.get("token") if isinstance(credentials, dict) else getattr(credentials, "token", None)
            if self.tokens.get(token) == 42:
                return self.humans[42], ""
            return self.machine, ""
        if method == "GET" and decoded == "/users":
            username = (params or {}).get("username")
            human = next((user for user in self.humans.values() if user["username"] == username), None)
            return ([human] if human is not None else []), ""
        if method == "GET" and decoded == "/projects/1/repository/files/src/app.py":
            return {
                "file_path": FILE_PATH, "ref": (params or {}).get("ref", HEAD),
                "commit_id": self.observed_sha, "blob_id": BLOB, "size": len(FILE_BYTES),
                "content_sha256": hashlib.sha256(FILE_BYTES).hexdigest(),
                "encoding": "base64", "content": base64.b64encode(FILE_BYTES).decode(),
            }, ""
        if method == "PUT" and decoded == "/projects/1/merge_requests/7/merge":
            if self.state == "opened":
                self.merge_calls += 1
                self.state = "merged"
                if self.lose_put_response:
                    raise ConnectorError("synthetic lost merge response", dispatched=True)
            return self.merge_request(), ""
        raise ConnectorError(f"unexpected synthetic call {method} {decoded}", dispatched=True)


class SyntheticAPI:
    """Only the HTTP transport for one selected read-only API prefix."""

    def __init__(self, loop):
        self.loop = loop
        self.reset()

    def reset(self, *, source_sha=MERGE, result=None, status=200, content_type="application/json"):
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []
        self.source_sha = source_sha
        self.result = STAND_RESULT if result is None else result
        self.status = status
        self.content_type = content_type
        self.body = None
        self.error = None
        self.before_response = None

    async def request(self, connection, method, path, *, body, content_type, timeout, max_bytes):
        self.calls.append((method, path, connection.paths))
        if self.before_response is not None:
            asyncio.run_coroutine_threadsafe(self.before_response(), self.loop).result(30)
        if self.error is not None:
            raise self.error
        payload = self.body if self.body is not None else {
            "source_sha": self.source_sha, "result": self.result,
        }
        return APIResult(
            self.status, {"content-type": self.content_type},
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
        )


class FakeGitLab(GitLab):
    def __init__(self, transport):
        super().__init__(connectors=None)
        self.transport = transport
        self.lifecycle = None

    async def request(self, method, path, *, credentials, params=None, json=None, raw=False,
                      max_bytes=2 * 1024 * 1024):
        return await self.transport.request(method, path, params=params, json=json, raw=raw,
                                            credentials=credentials)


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
        self.api = API(self)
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
        self.gitlab = transport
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
        if write and grant.read_only:
            raise PermissionError("This product account is read only.")
        return {"base_url": "https://gitlab.example", "account_scope": "full", "token": "token"}

    async def credentials_for_grant(self, grant, *, authorize=None, write=False):
        if authorize is not None:
            await authorize()
        if write and grant.read_only:
            raise PermissionError("This product account is read only.")
        if grant.kind == "api":
            product = grant.policy.get("product") or {}
            return {"kind": "personal", "base_url": STAND_BASE_URL, "token": "test",
                    "paths": [product["path_prefix"]]}
        token = "approver-token" if grant.id == "git-write" else "read-token"
        return {"base_url": "https://gitlab.example", "account_scope": "full", "token": token}


class FakeIdentity:
    """Synthetic existing-product identity admission for the authority path."""

    async def authorize_admission(self, db, grant):
        if grant.user_id != "owner":
            raise PermissionError("Product authority belongs to another requester.")


class ReviewedDelivery(unittest.IsolatedAsyncioTestCase):
    async def initialize_delivery(self, *, database_url="sqlite+aiosqlite:///:memory:", database_schema=""):
        directory = tempfile.TemporaryDirectory(prefix="reviewed-delivery-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name), database_url=database_url,
            product_mode="standalone", database_schema=database_schema, default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
        )
        self.settings.provision_models(("test",))
        self.database = Database(self.settings, self.security)
        self.database.product_identity = FakeIdentity()
        self.addAsyncCleanup(self.database.engine.dispose)
        self.service = self.database.acceptance
        self.transport = SyntheticGitLab()
        self.api = SyntheticAPI(asyncio.get_running_loop())
        patch.object(api_operations, "_TRANSPORT", self.api).start()
        self.connections = FakeConnections(self.database, self.transport)
        self.database.product_connections = self.connections
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch=TARGET_BRANCH,
            pipeline_source=PIPELINE_SOURCE, expected_target_protected=True,
            extra_required_checks=("extra",),
        )
        self.terms = EngineeringGoalTerms(
            version=1, allowed_targets=("workspace:session", "grant:grant"),
            allowed_effects=("read", "write", "publish"),
            deadline=datetime.now(UTC) + timedelta(minutes=10),
            acceptance_phase="source", acceptance_policy=self.policy,
        )
        self.snapshot = GoalContractSnapshot(
            generation=1, session_id="session", objective="Ship the change", terms=self.terms,
        )
        self.scope = RunScope(
            "session", "turn", "owner", self.settings.default_model,
            [Grant(id="grant", kind="gitlab", revision=1, credential="sealed", read_only=False,
                   policy={"product": {"account_scope": "full", "base_url": "https://gitlab.example", "personal_owner": False}})],
            "private", "web",
        )
        self.scope.goal_generation = 1
        self.scope.goal_contract = self.snapshot
        self.scope.product_grant = ProductGrant("owner", "1")
        async with self.database.sessions.begin() as db:
            db.add(User(id="owner", username="owner", display_name="Owner", password="unused",
                        auth_version=1, enabled=True, role="admin"))
            await db.flush()
            db.add(Connection(id="grant", owner_id="owner", kind="gitlab", name="GitLab",
                              credential="sealed", read_only=False, revision=1,
                              policy=json.dumps({"product": {
                                  "account_scope": "full", "base_url": "https://gitlab.example",
                                  "personal_owner": False,
                              }})))
            await db.flush()
            db.add(Session(id="session", owner_id="owner", model=self.settings.default_model,
                           visibility="private", surface="web", status="running", active_turn="turn"))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="owner", model=self.settings.default_model,
                        status="running", request_key="turn", request_fingerprint="turn",
                        prompt=self.security.seal("ship"), workflow_id="turn"))
            await db.flush()
            db.add(ProductTurnAuthority(turn_id="turn", actor_id="owner", authority_version="1"))
            db.add(Goal(session_id="session", owner_id="owner", auth_version=1, source_turn_id="turn",
                        objective=self.security.seal("Ship the change"), status="active", generation=1,
                        model=self.settings.default_model, connections='["grant"]',
                        grants_key=self.scope.grants_key,
                        contract_terms=self.security.seal(self.terms.model_dump_json())))
            db.add(GoalTurn(turn_id="turn", session_id="session", generation=1,
                            contract_snapshot=self.security.seal(self.snapshot.model_dump_json())))
        self.addCleanup(patch.stopall)
        patch.object(self.database.goals, "acceptance_owner_direction",
                     new=AsyncMock(return_value={
                         "session_id": "session", "generation": 1, "frontier_input_id": "turn",
                         "origin_turn_id": "turn", "objective": "Ship the change", "owner_inputs": [],
                     })).start()

    async def submit(self, *, iid=7, sha=HEAD):
        return await self.service.submit(
            self.scope, run_id=self.scope.root_run_id, call_id="call", input_id="turn",
            sha=sha, report="delivery report", evidence=(), merge_request_iid=iid,
        )

    async def adopt_candidate_pin(self) -> None:
        self.policy = self.policy.model_copy(update={
            "pinned_candidate": DeliveryCandidatePin(iid=7, mr_id=70, sha=HEAD, pipeline_id=11),
        })
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    async def complete_origin(self) -> None:
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "origin"
            binding = await db.get(GoalTurn, "turn")
            binding.settled, binding.decision = True, "complete"
            session = await db.get(Session, "session")
            session.active_turn = None

    async def open_review(self, submission_id: str) -> RunScope:
        await self.complete_origin()
        async with self.database.sessions.begin() as db:
            db.add(Session(id="reviewer", owner_id="owner", model=self.settings.default_model,
                            visibility="private", surface="web", status="running", active_turn="review"))
            await db.flush()
            db.add(Turn(id="review", session_id="reviewer", actor_id="owner",
                        model=self.settings.default_model, status="running", request_key="review",
                        request_fingerprint="review", prompt=self.security.seal("review"),
                        workflow_id="review"))
            await db.flush()
            db.add(GoalTurn(turn_id="review", session_id="session", generation=1,
                            contract_snapshot=self.security.seal(self.snapshot.model_dump_json())))
            db.add(ProductTurnAuthority(turn_id="review", actor_id="owner", authority_version="1"))
            await db.flush()
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            dispatch.reviewer_session_id, dispatch.reviewer_turn_id = "reviewer", "review"
            dispatch.state = "reviewing"
        scope = RunScope("reviewer", "review", "owner", self.settings.default_model,
                         self.scope.grants, "private", "web")
        scope.goal_generation = 1
        scope.goal_contract = self.snapshot
        scope.product_grant = ProductGrant("owner", "1")
        scope.acceptance_review_id = submission_id
        scope.delegation_depth = 1
        return scope

    async def read_review_file(self, reviewer_scope: RunScope, path=FILE_PATH) -> None:
        ctx = RunContext(
            deps=reviewer_scope, model=FunctionModel(lambda *_: None), usage=RunUsage(),
            run_id="review", tool_call_id="read-1",
        )
        material = await self.service.git_read(reviewer_scope, path, tree=False, ctx=ctx)
        self.assertEqual(material["content"], FILE_TEXT)

    async def read_and_accept(self, reviewer_scope: RunScope, judgments=()) -> None:
        await self.read_review_file(reviewer_scope)
        observation = ReviewOpinion(outcome="accepted", reason="read the pinned change")
        if judgments:
            with patch.object(self.service, "review_decision", AsyncMock(return_value=tuple(judgments))):
                await self.finish_review(reviewer_scope, observation)
        else:
            await self.finish_review(reviewer_scope, observation)

    async def finish_review(self, scope: RunScope, opinion: ReviewOpinion) -> None:
        await self.service.opinion(scope, opinion, input_id="review")
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "review")
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "review-fp"
            session = await db.get(Session, "reviewer")
            session.active_turn = None

    async def prepare_reviewed_delivery(self) -> str:
        submission_id = await self.submit()
        reviewer_scope = await self.open_review(submission_id)
        await self.read_and_accept(reviewer_scope)
        return submission_id

    async def enable_advisory_ci(self, required_checks=()) -> None:
        from taskonaut.acceptance_contracts import AdvisoryCIPolicy

        self.policy = self.policy.model_copy(update={
            "advisory_ci": AdvisoryCIPolicy(), "extra_required_checks": tuple(required_checks),
        })
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    async def adopt_stand(self) -> None:
        """Select one read-only API grant and pin its expected result digest."""
        from taskonaut.acceptance_contracts import DeliveryStandRequirement

        policy = {
            "require_approval": False, "allowed_effects": ["read"],
            "product": {"path_prefix": STAND_PREFIX, "target_sha256": STAND_TARGET},
        }
        async with self.database.sessions.begin() as db:
            db.add(Connection(id=API_GRANT, owner_id="owner", kind="api", name="Stand API",
                              credential="sealed", read_only=True, revision=1,
                              policy=json.dumps(policy)))
        self.scope.grants.append(Grant(
            id=API_GRANT, kind="api", revision=1, credential="sealed", read_only=True, policy=policy,
        ))
        self.policy = self.policy.model_copy(update={
            "stand": DeliveryStandRequirement(grant_id=API_GRANT, result_sha256=STAND_RESULT_SHA),
        })
        self.terms = self.terms.model_copy(update={
            "allowed_targets": (*self.terms.allowed_targets, f"grant:{API_GRANT}"),
            "acceptance_policy": self.policy,
        })
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            goal.connections = json.dumps([grant.id for grant in self.scope.grants])
            goal.grants_key = self.scope.grants_key
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())
        self.api.reset(source_sha=MERGE, result=STAND_RESULT)

    async def stand_record(self, submission_id: str) -> dict | None:
        async with self.database.sessions() as db:
            row = await db.get(AcceptanceRecord, identity(submission_id, "delivery_stand", "receipt"))
            if row is None:
                return None
            return json.loads(await self.service.objects.get(row.object_id))

    async def assert_pinned_delivery_merges(self):
        await self.adopt_candidate_pin()
        submission_id = await self.prepare_reviewed_delivery()
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        async with self.database.sessions() as db:
            _row, value = await self.service.load(db, submission_id)
            subject = value.candidate.subject
            self.assertEqual((subject.iid, subject.mr_id, subject.sha, subject.pipeline_id), (7, 70, HEAD, 11))
            merge_row = await db.get(AcceptanceRecord, identity(submission_id, "merge", "receipt"))
            assert merge_row is not None
            merge = json.loads(await self.service.objects.get(merge_row.object_id))
            self.assertEqual((merge["outcome"], merge["merge_commit_sha"]), ("merged", MERGE))
            decision = await self.service.final(db, submission_id)
            self.assertTrue(decision.accepted, decision.gaps)


class ReviewedDeliveryTests(ReviewedDelivery):
    async def asyncSetUp(self):
        configure_loop_debug()
        await self.initialize_delivery()

    async def test_sonar_observation_from_the_delivery_turn_joins_the_review_material(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        reviewer_scope = await self.open_review(submission_id)
        await self.read_review_file(reviewer_scope)
        async with self.database.sessions.begin() as db:
            await self.service.record(db, submission_id, "review_sonar", "delivery", {
                "head": HEAD, "project_key": "example:app", "branch": SOURCE_BRANCH,
                "findings": [{"rule": "docker:S6471", "message": "Pin the image."}],
            })
        async with self.database.sessions() as db:
            row, value = await self.service.load(db, submission_id)
            material = json.loads(await self.service._review_material(db, row, value, reviewer_scope))
        self.assertEqual([item["project_key"] for item in material["sonar_observations"]], ["example:app"])
        self.assertEqual(material["sonar_observations"][0]["findings"][0]["rule"], "docker:S6471")

    async def test_real_dispatch_merges_once_then_settles(self):
        await self.assert_pinned_delivery_merges()

    async def test_fast_forward_reviewed_flow(self):
        self.transport.fast_forward = True
        self.transport.merge_sha = None
        await self.adopt_candidate_pin()
        submission_id = await self.prepare_reviewed_delivery()
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            row = await db.get(AcceptanceRecord, identity(submission_id, "merge", "receipt"))
            merge = json.loads(await self.service.objects.get(row.object_id))
            self.assertEqual((merge["outcome"], merge["merge_commit_sha"]), ("merged", HEAD))
            decision = await self.service.final(db, submission_id)
            self.assertTrue(decision.accepted, decision.gaps)

    def test_fast_forward_requires_complete_provider_evidence(self):
        from app.integrations.gitlab import matching_merge, merge_result

        self.transport.fast_forward = True
        self.transport.state = "merged"
        self.transport.merge_sha = None
        mr = self.transport.merge_request()
        result = merge_result(mr, HEAD, fast_forward=True)
        self.assertEqual(result["result_sha"], HEAD)
        image = {**mr, **result}
        self.assertTrue(matching_merge(image, image))
        for field in ("merged_at", "reviewed_sha", "diff_head_sha", "id", "iid", "project_id",
                      "source_branch", "target_branch", "merge_commit_sha", "squash_commit_sha"):
            with self.subTest(field=field):
                ack = dict(image)
                del ack[field]
                self.assertFalse(matching_merge(ack, image))
        for field in ("merge_commit_sha", "squash_commit_sha", "merged_at", "diff_refs", "squash"):
            with self.subTest(missing=field), self.assertRaises(ConnectorError):
                bad = dict(mr)
                del bad[field]
                merge_result(bad, HEAD, fast_forward=True)
        for change in ({"sha": NEW}, {"diff_refs": {"head_sha": NEW}}, {"merged_at": "bad"},
                       {"squash": True}, {"state": "opened"}):
            with self.subTest(change=change), self.assertRaises(ConnectorError):
                merge_result({**mr, **change}, HEAD, fast_forward=True)
        with self.assertRaises(ConnectorError):
            merge_result(mr, HEAD)

    async def test_squash_only_records_the_result_not_the_reviewed_head(self):
        self.transport.merge_sha = None
        self.transport.squash_sha = MERGE
        await self.assert_pinned_delivery_merges()

    async def test_separate_merge_commit_is_final_after_squash(self):
        self.transport.squash_sha = "e" * 40
        await self.assert_pinned_delivery_merges()

    def test_squash_requires_exact_merged_head_and_unambiguous_result(self):
        from app.integrations.gitlab import matching_merge, merge_result

        mr = {**self.transport.merge_request(), "state": "merged", "squash": True, "squash_commit_sha": MERGE}
        args = {"project_id": "1", "iid": 7, "ref": SOURCE_BRANCH, "target_branch": TARGET_BRANCH, "sha": HEAD}
        ack = GitLab.merge_image(mr, args, merged=True)
        self.assertTrue(matching_merge(ack, ack))
        for field in ("id", "iid", "project_id", "source_branch", "target_branch", "result_sha",
                      "merge_commit_sha", "squash_commit_sha"):
            with self.subTest(field=field):
                self.assertFalse(matching_merge({**ack, field: "e" * 40}, ack))
        for change in (
            {"sha": "c" * 40}, {"state": "opened"}, {"squash": False}, {"squash_commit_sha": None},
            {"merge_commit_sha": "bad"}, {"merge_commit_sha": 10**39}, {"squash_commit_sha": "bad"},
        ):
            with self.subTest(change=change), self.assertRaises(ConnectorError):
                merge_result({**mr, **change}, HEAD)
        del mr["merge_commit_sha"]
        with self.assertRaises(ConnectorError):
            merge_result(mr, HEAD)

    async def test_opt_in_all_advisory_mr_pipeline_merges_once(self):
        await self.enable_advisory_ci()
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertTrue(decision.accepted, decision.gaps)
            self.assertEqual([(item.name, item.state) for item in decision.required_checks],
                             [("pipeline", "success")])

    async def test_owner_required_check_gates_all_advisory_pipeline_without_baseline(self):
        await self.enable_advisory_ci(required_checks=("extra",))
        self.transport.allow_failure = True
        self.transport.job_status = "failed"
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertEqual([(item.name, item.state) for item in decision.required_checks],
                         [("extra", "success")])
        self.assertIn("check_not_successful:test:failed", decision.advisories)
        self.assertFalse(any(path.endswith("/artifacts") for _, path, _ in self.transport.requests))

    async def test_absent_advisory_opt_in_keeps_all_advisory_pipeline_strict(self):
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        async with self.database.sessions() as db:
            session = await db.get(Session, "session")
            assert session is not None
            self.assertEqual(session.status, "idle")
            self.assertIsNone(session.active_turn)

    async def test_advisory_failed_check_confirmed_unchanged_merges_once(self):
        await self.enable_advisory_ci()
        self.transport.configure_unchanged_advisory_failure()
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertEqual([(item.name, item.state) for item in decision.required_checks],
                         [("pipeline", "success")])
        self.assertIn("check_not_successful:test:failed", decision.advisories)

    async def test_advisory_baseline_cannot_waive_owner_required_check(self):
        await self.enable_advisory_ci(required_checks=("test",))
        self.transport.configure_unchanged_advisory_failure()
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("check_not_successful:test:failed", {gap.code for gap in decision.gaps})
        self.assertIsNone(decision.required_checks[0].baseline_pipeline_id)

    async def test_unchanged_failure_of_required_job_on_publication_read_blocks_merge(self):
        await self.enable_advisory_ci(required_checks=("test",))
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()

        def fail_on_publication(read_count):
            if read_count == 2:
                self.transport.configure_unchanged_advisory_failure()

        self.transport.on_jobs_read = fail_on_publication
        await self.service.advance(submission_id)
        self.assertFalse(any(path.endswith("/artifacts") for _, path, _ in self.transport.requests))
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))

    async def test_unprotected_target_cannot_supply_a_failure_baseline(self):
        self.policy = self.policy.model_copy(update={"expected_target_protected": False})
        await self.enable_advisory_ci()
        self.transport.branch_protected = False
        self.transport.configure_unchanged_advisory_failure()
        submission_id = await self.prepare_reviewed_delivery()

        await self.service.advance(submission_id)

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        self.assertFalse(any(path.endswith("/artifacts") for _, path, _ in self.transport.requests))

    async def test_advisory_failed_check_without_baseline_never_merges(self):
        await self.enable_advisory_ci()
        self.transport.configure_unchanged_advisory_failure(missing_baseline=True)
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)

    async def test_advisory_stale_target_base_never_merges(self):
        await self.enable_advisory_ci()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.target_head = "e" * 40

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)

    async def test_advisory_changed_diff_base_never_merges(self):
        await self.enable_advisory_ci()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.mr_diff_base = "e" * 40

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)

    async def test_advisory_green_delivery_reads_no_baseline_pipeline(self):
        await self.enable_advisory_ci()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.requests.clear()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        self.assertFalse([
            request for request in self.transport.requests
            if request[1] == "/projects/1/pipelines" and request[2].get("sha") == NEW
        ])

    async def test_advisory_opt_in_merge_still_requires_host_continuation(self):
        await self.enable_advisory_ci()
        self.transport.allow_failure = True
        await self.submit()
        args = {
            "project_id": "1", "iid": 7, "sha": HEAD, "ref": SOURCE_BRANCH,
            "source": PIPELINE_SOURCE, "pipeline_id": 11, "target_branch": TARGET_BRANCH,
        }
        with self.assertRaisesRegex(PermissionError, "verified host continuation"):
            await self.database.authorize_goal_tool(
                self.scope, "gitlab_merge_merge_request", args, grant_id="grant",
            )

    async def test_opt_in_all_advisory_rejects_extra_required_retry_failure_before_write(self):
        await self.enable_advisory_ci(required_checks=("extra",))
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()

        def fail_retry(read_count):
            if read_count >= 2:
                self.transport.extra_job_status = "failed"

        self.transport.on_jobs_read = fail_retry
        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))

    async def test_opt_in_all_advisory_rejects_canceled_extra_required_before_write(self):
        await self.enable_advisory_ci(required_checks=("extra",))
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()

        def cancel_retry(read_count):
            if read_count >= 2:
                self.transport.extra_job_status = "canceled"

        self.transport.on_jobs_read = cancel_retry
        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))

    async def test_advisory_opt_in_rechecks_target_protection_before_write(self):
        await self.enable_advisory_ci()
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.branch_protected = False

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))

    async def test_protection_changed_during_final_ci_read_blocks_merge(self):
        await self.enable_advisory_ci()
        self.transport.allow_failure = True
        submission_id = await self.prepare_reviewed_delivery()

        def unprotect_on_final_read(read_count):
            if read_count == 2:
                self.transport.branch_protected = False

        self.transport.on_jobs_read = unprotect_on_final_read
        await self.service.advance(submission_id)
        self.assertFalse(self.transport.branch_protected)
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))

    async def test_pinned_candidate_refuses_other_iid_or_head_before_gitlab(self):
        await self.adopt_candidate_pin()
        with patch.object(self.connections, "credentials_for_grant", new_callable=AsyncMock) as credentials:
            for iid, sha in ((8, HEAD), (7, NEW)):
                with self.subTest(iid=iid, sha=sha), self.assertRaisesRegex(PermissionError, "owner's pinned candidate"):
                    await self.submit(iid=iid, sha=sha)
            credentials.assert_not_awaited()
        self.assertEqual(self.transport.merge_calls, 0)

    async def test_pinned_candidate_refuses_different_provider_id_or_pipeline_before_review(self):
        await self.adopt_candidate_pin()
        mr = self.transport.merge_request()
        for changed in ({**mr, "id": 71}, {**mr, "head_pipeline": {**mr["head_pipeline"], "id": 12}}):
            with (
                self.subTest(changed=changed),
                patch.object(self.transport, "merge_request", return_value=changed),
                self.assertRaisesRegex(PermissionError, "different merge request identity or pipeline"),
            ):
                await self.submit()
        async with self.database.sessions() as db:
            self.assertEqual((await db.scalars(select(AcceptanceDispatch))).all(), [])
        self.assertEqual(self.transport.merge_calls, 0)

    async def publish_fixture_merge(self, gitlab, *, pipeline_id, source):
        args = {
            "project_id": "1", "iid": 7, "sha": HEAD, "ref": SOURCE_BRANCH,
            "source": source, "pipeline_id": pipeline_id, "target_branch": TARGET_BRANCH,
        }
        config = gitlab.configuration({
            "base_url": "https://gitlab.example", "account_scope": "full", "token": "token",
        })
        return await gitlab.publish(
            "gitlab_merge_merge_request", args, "PUT", "/projects/1/merge_requests/7/merge", {"sha": HEAD}, config,
        )

    async def test_merge_refuses_pipeline_replacement_seen_only_in_final_mr_read(self):
        gitlab = FakeGitLab(self.transport)
        lifecycle = SimpleNamespace(prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock())
        gitlab.lifecycle = lifecycle
        mr_path = "/projects/1/merge_requests/7"
        request = gitlab.request
        mr_reads = 0

        async def change_only_final_mr(method, path, **kwargs):
            nonlocal mr_reads
            value, next_page = await request(method, path, **kwargs)
            if method == "GET" and path == mr_path:
                mr_reads += 1
                if mr_reads == 2:
                    value["head_pipeline"]["id"] = 12
            return value, next_page

        failure = None
        with patch.object(gitlab, "request", new=change_only_final_mr):
            try:
                await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
            except ConnectorError as error:
                failure = error

        self.assertEqual((mr_reads, self.transport.merge_calls, lifecycle.prepare.await_count), (2, 0, 0))
        assert failure is not None
        self.assertIs(failure.dispatched, False)
        self.assertIn("exact delivery head pipeline", str(failure))

    async def test_merge_refuses_non_mergeable_states_before_dispatch(self):
        cases = (
            ("draft", {"draft": True}),
            ("wip", {"work_in_progress": True}),
            ("conflicts", {"has_conflicts": True}),
            ("cannot_be_merged", {"merge_status": "cannot_be_merged"}),
            ("need_rebase", {"detailed_merge_status": "need_rebase"}),
        )
        for label, patch_fields in cases:
            with self.subTest(case=label):
                gitlab = FakeGitLab(self.transport)
                lifecycle = SimpleNamespace(prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock())
                gitlab.lifecycle = lifecycle
                request = gitlab.request

                async def patched_mr(method, path, **kwargs):
                    value, next_page = await request(method, path, **kwargs)
                    if method == "GET" and path == "/projects/1/merge_requests/7":
                        value = {**value, **patch_fields}
                    return value, next_page

                failure = None
                with patch.object(gitlab, "request", new=patched_mr):
                    try:
                        await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
                    except ConnectorError as error:
                        failure = error

                self.assertEqual((self.transport.merge_calls, lifecycle.prepare.await_count), (0, 0))
                assert failure is not None
                self.assertIs(failure.dispatched, False)
                self.assertEqual(failure.code, "merge_not_ready")

    async def test_merge_discussion_inventory_guards_dispatch(self):
        def discussion(identity, note_id, *, resolvable, resolved=None):
            note = {"id": note_id, "type": "DiscussionNote" if resolvable else None,
                    "resolvable": resolvable, "noteable_id": 70, "noteable_iid": 7,
                    "noteable_type": "MergeRequest", "body": "private review text"}
            if resolved is not None:
                note["resolved"] = resolved
            return {"id": identity * 40, "individual_note": not resolvable, "notes": [note]}

        normal = discussion("a", 1, resolvable=False)
        resolved = discussion("b", 2, resolvable=True, resolved=True)
        unresolved = discussion("c", 3, resolvable=True, resolved=False)
        for pages in (
            {1: ([normal], "2"), 2: ([unresolved], "")},
            {1: ([discussion("a", 1, resolvable=True)], "")},
            {1: ([normal], None)},
            {1: ([normal], "3")},
            {1: ([normal], "2"), 2: ([normal], "")},
            {1: ([], "2")},
            {1: ([{**resolved, "notes": [{**resolved["notes"][0], "noteable_id": 71}]}], "")},
            {1: ([{**resolved, "notes": [{**resolved["notes"][0], "type": "unknown"}]}], "")},
        ):
            with self.subTest(pages=pages):
                self.transport.discussion_pages = pages
                gitlab = FakeGitLab(self.transport)
                gitlab.lifecycle = SimpleNamespace(prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock())
                with self.assertRaises(ConnectorError) as failure:
                    await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
                self.assertNotIn("private review text", str(failure.exception))
                self.assertEqual(self.transport.merge_calls, 0)
                gitlab.lifecycle.prepare.assert_not_awaited()

        self.transport.discussion_error = ConnectorError("private review text", dispatched=True)
        with self.assertRaises(ConnectorError) as failure:
            await self.publish_fixture_merge(FakeGitLab(self.transport), pipeline_id=11, source=PIPELINE_SOURCE)
        self.assertNotIn("private review text", str(failure.exception))
        self.assertFalse(failure.exception.dispatched)
        self.assertEqual(self.transport.merge_calls, 0)

        self.transport.discussion_error = None
        self.transport.discussion_pages = {1: ([normal], "2"), 2: ([resolved], "")}
        result = await self.publish_fixture_merge(FakeGitLab(self.transport), pipeline_id=11, source=PIPELINE_SOURCE)
        self.assertEqual((result["state"], self.transport.merge_calls), ("merged", 1))

    async def test_merge_discussion_optional_identity_and_resolution_profiles(self):
        def thread(note_type, *, resolvable, iid_marker, resolved_marker):
            note = {"id": 1, "type": note_type, "resolvable": resolvable,
                    "noteable_id": 70, "noteable_type": "MergeRequest"}
            if iid_marker != "absent":
                note["noteable_iid"] = iid_marker
            if resolved_marker != "absent":
                note["resolved"] = resolved_marker
            return {"id": "a" * 40, "individual_note": note_type is None, "notes": [note]}

        gitlab = FakeGitLab(self.transport)
        config = gitlab.configuration({
            "base_url": "https://gitlab.example", "account_scope": "full", "token": "token",
        })
        for note_type, resolvable, resolved_values in (
            ("DiscussionNote", True, (True,)),
            ("DiffNote", True, (True,)),
            (None, False, ("absent", None, False)),
        ):
            for iid in ("absent", None, 7):
                for resolved in resolved_values:
                    with self.subTest(note_type=note_type, iid=iid, resolved=resolved):
                        self.transport.state = "opened"
                        self.transport.merge_calls = 0
                        self.transport.discussion_pages = {
                            1: ([thread(note_type, resolvable=resolvable, iid_marker=iid,
                                        resolved_marker=resolved)], ""),
                        }
                        result = await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
                        self.assertEqual((result["state"], self.transport.merge_calls), ("merged", 1))

        for iid, resolved in ((8, True), ("7", True), (True, True), (7, "absent"), (7, None),
                              (7, "true"), (None, False)):
            with self.subTest(iid=iid, resolved=resolved):
                self.transport.state = "opened"
                self.transport.merge_calls = 0
                self.transport.discussion_pages = {
                    1: ([thread("DiffNote", resolvable=True, iid_marker=iid, resolved_marker=resolved)], ""),
                }
                with self.assertRaises(ConnectorError):
                    await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
                self.assertEqual(self.transport.merge_calls, 0)

        self.transport.discussion_pages = {
            1: ([thread(None, resolvable=False, iid_marker=None, resolved_marker="invalid")], ""),
        }
        with self.assertRaises(ConnectorError):
            await gitlab.require_resolved_merge_discussions("1", 7, 70, config)

    async def test_merge_uses_selected_push_pipeline_when_mr_has_its_own_pipeline(self):
        gitlab = FakeGitLab(self.transport)
        self.transport.observed_pipeline_id = 23
        self.transport.observed_pipeline_ref = SOURCE_BRANCH
        self.transport.observed_pipeline_source = "push"

        with self.assertRaisesRegex(ConnectorError, "exact current successful pipeline"):
            await self.publish_fixture_merge(gitlab, pipeline_id=11, source="push")
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))

        result = await self.publish_fixture_merge(gitlab, pipeline_id=23, source="push")

        self.assertEqual((result["state"], self.transport.merge_calls), ("merged", 1))

    async def test_confirmed_without_host_result_recovers_while_continuation_active(self):
        submission_id = await self.prepare_reviewed_delivery()
        original_record = self.service.record
        original_close = self.service._close_merge_scope
        state = {"record": False, "close": True}

        async def record(db, sid, kind, key, value):
            if kind == "merge" and not state["record"]:
                state["record"] = True
                return None
            return await original_record(db, sid, kind, key, value)

        async def close(scope, origin):
            if state["close"]:
                state["close"] = False
                return
            return await original_close(scope, origin)

        with patch.object(self.service, "record", new=record), \
                patch.object(self.service, "_close_merge_scope", new=close):
            first = await self.service.merge_delivery(submission_id)
        self.assertIsNotNone(first)
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        # The continuation turn is still active: this is the crash gap before close.
        from sqlalchemy import select as sa_select

        from taskonaut.models import Effect

        async with self.database.sessions() as db:
            active = await db.get(Session, "session")
            merge_turn = self.service.merge_turn_id(submission_id)
            self.assertEqual(active.active_turn, merge_turn)
            rows = [row for row in (await db.scalars(sa_select(Effect).where(
                Effect.session_id == "session",
            ))).all() if row.tool_name.endswith("merge_merge_request")]
            self.assertEqual(len(rows), 1)
            evidence = json.loads(self.security.unseal(rows[0].resolution))
            evidence["host_result"] = None
            rows[0].resolution = self.security.seal(json.dumps(evidence))
            await db.commit()

        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            self.assertTrue(decision.accepted, decision.gaps)

    async def test_saved_ack_before_confirm_recovers_without_second_put(self):
        await self.assert_saved_ack_recovers()

    async def test_squash_ack_before_confirm_recovers_without_second_put(self):
        self.transport.merge_sha = None
        self.transport.squash_sha = MERGE
        await self.assert_saved_ack_recovers()

    async def test_fast_forward_ack_before_confirm_recovers_without_second_put(self):
        self.transport.fast_forward = True
        self.transport.merge_sha = None
        await self.assert_saved_ack_recovers()

    async def test_fast_forward_foreign_ack_is_not_saved(self):
        self.transport.fast_forward = True
        self.transport.merge_sha = None
        gitlab = FakeGitLab(self.transport)
        lifecycle = SimpleNamespace(prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock())
        gitlab.lifecycle = lifecycle
        request = gitlab.request

        async def foreign_put(method, path, **kwargs):
            value, metadata = await request(method, path, **kwargs)
            if method == "PUT":
                value["id"] = 71
            return value, metadata

        gitlab.request = foreign_put
        with patch.object(gitlab, "publication_checks", new=AsyncMock(return_value={})), self.assertRaises(ConnectorError):
            await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
        lifecycle.acknowledge.assert_not_awaited()
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_fast_forward_requires_matching_fresh_readback(self):
        self.transport.fast_forward = True
        self.transport.merge_sha = None
        gitlab = FakeGitLab(self.transport)
        lifecycle = SimpleNamespace(prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock())
        gitlab.lifecycle = lifecycle
        request = gitlab.request

        async def changed_readback(method, path, **kwargs):
            value, metadata = await request(method, path, **kwargs)
            if method == "GET" and path.endswith("/merge_requests/7") and self.transport.state == "merged":
                value["merged_at"] = "2026-12-03T00:00:00+00:00"
            return value, metadata

        gitlab.request = changed_readback
        with patch.object(gitlab, "publication_checks", new=AsyncMock(return_value={})), self.assertRaises(ConnectorError):
            await self.publish_fixture_merge(gitlab, pipeline_id=11, source=PIPELINE_SOURCE)
        lifecycle.acknowledge.assert_awaited_once()
        self.assertEqual(self.transport.merge_calls, 1)
        self.assertEqual(lifecycle.observe.await_args.args[0], "unknown")

    async def test_fast_forward_project_uses_only_unmodified_identity_and_method(self):
        gitlab = GitLab(None)
        config = SimpleNamespace(base_url="https://git.example.test", token=uuid4().hex)
        project = {"id": 1, "merge_method": "ff", "runners_token": uuid4().hex}
        value = {"merge_commit_sha": None, "squash_commit_sha": None}
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=project))
        async with httpx.AsyncClient(transport=transport) as client:
            with patch.object(gitlab, "_client", return_value=client), patch.object(
                gitlab, "configuration", return_value=config,
            ):
                observed, _ = await gitlab.request("GET", "/projects/1", credentials=config)
                self.assertTrue(observed.redacted)
                self.assertEqual(observed["runners_token"], "[redacted]")
                self.assertTrue(await gitlab.fast_forward_project(value, "1", config))
                project["merge_method"] = config.token
                self.assertFalse(await gitlab.fast_forward_project(value, "1", config))

    async def test_fast_forward_project_must_be_exact_and_explicit(self):
        gitlab = FakeGitLab(self.transport)
        value = {"merge_commit_sha": None, "squash_commit_sha": None}
        for project in ({"id": 2, "merge_method": "ff"}, {"id": 1},
                        {"id": 1, "merge_method": "merge"}, {"id": "1", "merge_method": "ff"}):
            with self.subTest(project=project), patch.object(gitlab, "request", new=AsyncMock(return_value=(project, ""))):
                self.assertFalse(await gitlab.fast_forward_project(value, "1", None))

    async def assert_saved_ack_recovers(self):
        submission_id = await self.prepare_reviewed_delivery()
        original_record = self.service.record
        original_close = self.service._close_merge_scope
        state = {"record": False, "close": True}

        async def record(db, sid, kind, key, value):
            if kind == "merge" and not state["record"]:
                state["record"] = True
                return None
            return await original_record(db, sid, kind, key, value)

        async def close(scope, origin):
            if state["close"]:
                state["close"] = False
                return
            return await original_close(scope, origin)

        with patch.object(self.service, "record", new=record), \
                patch.object(self.service, "_close_merge_scope", new=close):
            await self.service.merge_delivery(submission_id)
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        from sqlalchemy import select as sa_select

        from taskonaut.models import Effect

        async with self.database.sessions() as db:
            rows = [row for row in (await db.scalars(sa_select(Effect).where(
                Effect.session_id == "session",
            ))).all() if row.tool_name.endswith("merge_merge_request")]
            self.assertEqual(len(rows), 1)
            evidence = json.loads(self.security.unseal(rows[0].resolution))
            self.assertIsInstance(evidence.get("acknowledgement"), dict)
            evidence["phase"] = "dispatch_claimed"
            evidence["observations"] = []
            evidence["readbacks"] = []
            evidence["host_result"] = None
            rows[0].resolution = self.security.seal(json.dumps(evidence))
            rows[0].state = "pending"
            await db.commit()

        # Real advance, real assigned reviewer, own acknowledged pending effect.
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            self.assertTrue(decision.accepted, decision.gaps)

    async def merge_before_close(self, submission_id: str):
        """Run the one merge but leave the continuation active and no receipt."""
        original_record = self.service.record
        original_close = self.service._close_merge_scope
        state = {"record": False, "close": True}

        async def record(db, sid, kind, key, value):
            if kind == "merge" and not state["record"]:
                state["record"] = True
                return None
            return await original_record(db, sid, kind, key, value)

        async def close(scope, origin):
            if state["close"]:
                state["close"] = False
                return
            return await original_close(scope, origin)

        with patch.object(self.service, "record", new=record), \
                patch.object(self.service, "_close_merge_scope", new=close):
            return await self.service.merge_delivery(submission_id)

    async def test_reviewer_assignment_rereads_under_lock(self):
        submission_id = await self.submit()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "origin"
            binding = await db.get(GoalTurn, "turn")
            binding.settled, binding.decision = True, "complete"
            session = await db.get(Session, "session")
            session.active_turn = None
            db.add(Session(id="winner", owner_id="owner", model=self.settings.default_model,
                           visibility="private", surface="web", status="completed"))

        original_lock = self.database.goals.lock

        async def lock_with_winner(db, actor, session_id):
            await original_lock(db, actor, session_id)
            # The competing admission committed its assignment under the lock.
            dispatch = await db.get(AcceptanceDispatch, submission_id, populate_existing=True)
            dispatch.reviewer_session_id = "winner"
            dispatch.state = "reviewing"

        with patch.object(self.database.goals, "lock", new=lock_with_winner):
            reviewer = await DelegationService(self.database).start_acceptance_review(submission_id)
        self.assertEqual(reviewer, "winner")
        async with self.database.sessions() as db:
            sessions = (await db.scalars(select(Session).where(Session.title == "Acceptance review"))).all()
            self.assertEqual(sessions, [])

    async def test_deleted_source_branch_recovers_without_second_put(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.merge_before_close(submission_id)
        self.transport.source_branch_gone = True
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            self.assertTrue(decision.accepted, decision.gaps)

    async def test_moved_source_branch_recovers_without_second_put(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.merge_before_close(submission_id)
        self.transport.source_head = "e" * 40
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            self.assertTrue(decision.accepted, decision.gaps)

    async def test_changed_frontier_never_writes(self):
        submission_id = await self.prepare_reviewed_delivery()
        async with self.database.sessions.begin() as db:
            row = await db.get(Turn, "turn")
            row.created_at = "2000-01-01T00:00:00+00:00"
            binding = await db.get(GoalTurn, "turn")
            binding.decision = "complete"
            db.add(Turn(id="newer", session_id="session", actor_id="owner",
                        model=self.settings.default_model, status="completed", request_key="newer",
                        request_fingerprint="newer", prompt=self.security.seal("newer"),
                        workflow_id="newer", created_at="2026-12-02T00:00:00+00:00"))
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.merge_calls, 0)

    async def test_revoked_grant_never_writes(self):
        submission_id = await self.prepare_reviewed_delivery()
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "grant")
            connection.read_only = True
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.merge_calls, 0)

    async def test_foreign_merge_never_yields_a_positive_receipt(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.state = "merged"
        self.transport.merge_sha = "d" * 40
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.merge_calls, 0)
        async with self.database.sessions() as db:
            merge_row = await db.get(AcceptanceRecord, identity(submission_id, "merge", "receipt"))
            assert merge_row is not None
            merge = json.loads(await self.service.objects.get(merge_row.object_id))
            self.assertEqual(merge["outcome"], "foreign")
            decision = await self.service.final(db, submission_id)
            self.assertFalse(decision.accepted)

    async def test_lost_put_response_is_unknown_and_never_positive(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.lose_put_response = True
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            merge_row = await db.get(AcceptanceRecord, identity(submission_id, "merge", "receipt"))
            assert merge_row is not None
            merge = json.loads(await self.service.objects.get(merge_row.object_id))
            self.assertEqual(merge["outcome"], "unknown")
            decision = await self.service.final(db, submission_id)
            self.assertFalse(decision.accepted)

    async def test_submit_requires_the_exact_merge_request_iid(self):
        with self.assertRaisesRegex(PermissionError, "merge request IID"):
            await self.submit(iid=None)

    async def test_model_merge_is_refused(self):
        await self.submit()
        args = {
            "project_id": "1", "iid": 7, "sha": HEAD, "ref": SOURCE_BRANCH,
            "source": PIPELINE_SOURCE, "pipeline_id": 11, "target_branch": TARGET_BRANCH,
        }
        with self.assertRaisesRegex(PermissionError, "verified host continuation"):
            await self.database.authorize_goal_tool(
                self.scope, "gitlab_merge_merge_request", args, grant_id="grant",
            )

    async def test_stand_exact_match_records_receipt_and_accepts(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("merged", 1))
        self.assertEqual(self.api.calls, [("GET", STAND_PREFIX, (STAND_PREFIX,))])
        receipt = await self.stand_record(submission_id)
        assert receipt is not None
        self.assertEqual(receipt["candidate"]["session_id"], "session")
        self.assertEqual(receipt["candidate"]["generation"], 1)
        self.assertEqual(receipt["grant_id"], API_GRANT)
        self.assertEqual(receipt["merge_commit_sha"], MERGE)
        self.assertEqual(receipt["source_sha"], MERGE)
        self.assertEqual(receipt["result_sha256"], STAND_RESULT_SHA)
        self.assertEqual(receipt["target_sha256"], STAND_TARGET)
        self.assertNotIn("result", receipt)
        self.assertNotIn("token", json.dumps(receipt))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertTrue(decision.accepted, decision.gaps)
            for kind in ("merge", "delivery_stand"):
                proof = identity(submission_id, kind, "receipt")
                self.assertIn(proof, decision.receipt_references)
                self.assertIsNotNone(await db.get(AcceptanceRecord, proof))
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        self.assertEqual(len(self.api.calls), 1)

    async def test_no_stand_option_never_reads_api(self):
        submission_id = await self.prepare_reviewed_delivery()

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual(self.api.calls, [])
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertTrue(decision.accepted, decision.gaps)

    async def test_no_stand_replays_an_existing_goal_command_receipt(self):
        body = NewMessage.model_validate({
            "prompt": "/goal edit Recovered delivery", "request_key": "previous-delivery",
            "goal_generation": 1, "goal_status": "active",
            "engineering_contract": {
                "version": 1, "allowed_targets": ["grant:grant"], "allowed_effects": ["read", "publish"],
                "deadline": None, "acceptance_phase": "source",
                "acceptance_policy": {
                    "kind": "delivery", "grant_id": "grant", "project_id": "1", "target_branch": "develop",
                },
            },
        })
        receipt_id = hashlib.sha256(b"goal:session:owner:previous-delivery").hexdigest()
        async with self.database.sessions.begin() as db:
            owner = await db.get(User, "owner")
            assert owner is not None
            owner.product_grant = self.scope.product_grant
            goal = await db.get(Goal, "session")
            assert goal is not None
            saved = {"goal": self.database.goals.view(goal)}
            db.add(GoalReceipt(
                id=receipt_id, session_id="session", result=self.security.seal(json.dumps(saved)),
                # Fingerprint captured before the optional stand field was added.
                fingerprint="1e29b431e9c87928f595dd41f740da952307e90e175bacbbc844eada375f0ab9",
            ))
        self.assertEqual(await self.database.goals.command(owner, "session", body), saved)

        payload = body.model_dump(mode="json")
        payload["engineering_contract"]["acceptance_policy"]["stand"] = {
            "grant_id": API_GRANT, "result_sha256": STAND_RESULT_SHA,
        }
        with self.assertRaises(HTTPException) as conflict:
            await self.database.goals.command(owner, "session", NewMessage.model_validate(payload))
        self.assertEqual(conflict.exception.status_code, 409)

        payload = body.model_dump(mode="json")
        payload["engineering_contract"]["acceptance_policy"]["pinned_candidate"] = {
            "iid": 7, "mr_id": 70, "sha": HEAD, "pipeline_id": 11,
        }
        with self.assertRaises(HTTPException) as conflict:
            await self.database.goals.command(owner, "session", NewMessage.model_validate(payload))
        self.assertEqual(conflict.exception.status_code, 409)

    async def test_foreign_merge_never_reads_stand(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.state = "merged"
        self.transport.merge_sha = "d" * 40

        await self.service.advance(submission_id)

        self.assertEqual(self.transport.merge_calls, 0)
        self.assertEqual(self.api.calls, [])
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertFalse(decision.accepted)

    async def test_stale_stand_before_window_is_pending(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()
        self.api.source_sha = "f" * 40

        self.assertFalse(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 1)
        self.assertTrue(self.api.calls)
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            self.assertEqual(dispatch.state, "waiting_target")
            self.assertIsNone(await self.service.final(db, submission_id))
        self.api.source_sha = MERGE
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        self.assertEqual(len(self.api.calls), 2)

    async def test_unavailable_stand_before_window_is_pending(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()
        self.api.status = 404
        self.api.body = {"message": "not deployed yet"}

        self.assertFalse(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 1)
        self.assertTrue(self.api.calls)
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            self.assertEqual(dispatch.state, "waiting_target")
            self.assertIsNone(await self.service.final(db, submission_id))
        with patch("taskonaut.delivery_stand.OBSERVATION_WINDOW", timedelta(0)):
            self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertEqual([gap.code for gap in decision.gaps], ["delivery_stand_unconfirmed"])
        self.assertEqual(self.transport.merge_calls, 1)
        self.assertEqual(len(self.api.calls), 1)

    async def test_stand_window_expires_before_dispatch_after_credentials(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()
        credentials = self.connections.credentials_for_grant
        advance_by = timedelta(0)

        class StandClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + advance_by

        async def delayed(grant, **kwargs):
            nonlocal advance_by
            result = await credentials(grant, **kwargs)
            if grant.kind == "api":
                advance_by = timedelta(minutes=6)
            return result

        with patch("taskonaut.delivery_stand.datetime", StandClock), patch.object(
            self.connections, "credentials_for_grant", delayed,
        ):
            self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        self.assertEqual(self.api.calls, [])
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertEqual([gap.code for gap in decision.gaps], ["delivery_stand_unconfirmed"])

    async def test_wrong_stand_result_is_final_rejection(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()
        self.api.result = {"status": "red"}

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertFalse(decision.accepted)
            self.assertFalse(decision.pending)

    async def test_stand_grant_change_during_read_is_not_accepted(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()

        async def revoke():
            async with self.database.sessions.begin() as db:
                connection = await db.get(Connection, API_GRANT)
                connection.revision = 2

        self.api.before_response = revoke
        await self.service.advance(submission_id)

        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None
            self.assertFalse(decision.accepted)
        self.assertIsNone(await self.stand_record(submission_id))

    async def test_stand_generation_change_during_read_is_not_accepted(self):
        await self.adopt_stand()
        submission_id = await self.prepare_reviewed_delivery()

        async def supersede():
            async with self.database.sessions.begin() as db:
                goal = await db.get(Goal, "session")
                goal.generation += 1

        self.api.before_response = supersede
        await self.service.advance(submission_id)

        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            self.assertIsNone(decision)
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            self.assertEqual(dispatch.state, "obsolete")
        self.assertIsNone(await self.stand_record(submission_id))

    async def test_stand_admission_accepts_selected_read_only_api_grant(self):
        await self.adopt_stand()

        self.database.goals.bind_targets(self.terms, "session", self.scope.grants)

    async def test_stand_admission_rejects_missing_explicit_target(self):
        await self.adopt_stand()
        terms = self.terms.model_copy(update={
            "allowed_targets": ("workspace:session", "grant:grant"),
        })

        with self.assertRaises(HTTPException):
            self.database.goals.bind_targets(terms, "session", self.scope.grants)

    async def test_stand_admission_rejects_writable_api_grant(self):
        await self.adopt_stand()
        grants = [replace(grant, read_only=False) if grant.id == API_GRANT else grant
                  for grant in self.scope.grants]

        with self.assertRaises(HTTPException):
            self.database.goals.bind_targets(self.terms, "session", grants)

    async def test_stand_admission_rejects_disallowed_api_read(self):
        await self.adopt_stand()
        grants = [
            replace(grant, policy={**grant.policy, "allowed_tools": ["api_write"]})
            if grant.id == API_GRANT else grant
            for grant in self.scope.grants
        ]

        with self.assertRaises(HTTPException):
            self.database.goals.bind_targets(self.terms, "session", grants)

    async def test_stand_admission_rejects_missing_path_prefix(self):
        await self.adopt_stand()
        grants = [
            replace(grant, policy={**grant.policy, "product": {"target_sha256": STAND_TARGET}})
            if grant.id == API_GRANT else grant
            for grant in self.scope.grants
        ]

        with self.assertRaises(HTTPException):
            self.database.goals.bind_targets(self.terms, "session", grants)

    async def enable_external_decision(self, approvers=((42, "reviewer"),), deadline=None) -> None:
        """Select the external decision path on the existing delivery terms."""
        external = ExternalDecisionPolicy(approvers=tuple(
            ExternalApprover(user_id=user_id, username=username) for user_id, username in approvers
        ))
        self.policy = self.policy.model_copy(update={"external_decision": external})
        fields = {"acceptance_policy": self.policy}
        if deadline is not None:
            fields["deadline"] = deadline
        self.terms = self.terms.model_copy(update=fields)
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    async def enable_structured_review(self, approvers=((42, "reviewer"),)) -> None:
        """Opt into both judgments on the external-decision delivery policy."""
        await self.enable_external_decision(approvers=approvers)
        self.policy = self.policy.model_copy(update={"structured_review": StructuredReviewPolicy()})
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    @staticmethod
    def judgments(technical="accepted", product="accepted") -> tuple[ReviewJudgment, ...]:
        return (
            ReviewJudgment(area="technical", verdict=technical,
                           rationale="The pinned change implements the reviewed source behaviour."),
            ReviewJudgment(area="product", verdict=product,
                           rationale="The pinned change matches the owner's requested product result."),
        )

    async def adopt_writable_grant(self, connection_id="git-write") -> None:
        """Add one writable GitLab grant whose principal may be the approver."""
        policy = {
            "require_approval": False, "allowed_effects": ["read", "write", "publish"],
            "product": {"account_scope": "full", "base_url": "https://gitlab.example",
                        "personal_owner": False},
        }
        async with self.database.sessions.begin() as db:
            db.add(Connection(id=connection_id, owner_id="owner", kind="gitlab", name="GitLab write",
                              credential="sealed", read_only=False, revision=1,
                              policy=json.dumps(policy)))
        self.scope.grants.append(Grant(
            id=connection_id, kind="gitlab", revision=1, credential="sealed", read_only=False,
            policy=policy,
        ))
        self.scope.grants.sort(key=lambda grant: grant.id)
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.connections = json.dumps([grant.id for grant in self.scope.grants])
            goal.grants_key = self.scope.grants_key

    async def external_record(self, submission_id: str, kind: str) -> dict | None:
        async with self.database.sessions() as db:
            row = await db.get(AcceptanceRecord, identity(submission_id, "external_decision", kind))
            if row is None:
                return None
            return json.loads(await self.service.objects.get(row.object_id))

    def decision_note(self, token, sha=HEAD, author=42, note_id=1):
        user = self.transport.humans.get(author, self.transport.machine)
        return {
            "id": note_id, "body": f"taskonaut-decision {token} {sha}",
            "author": {"id": author, "username": user["username"], "state": "active"},
            "system": False, "project_id": 1, "noteable_iid": 7,
            "noteable_type": "MergeRequest", "created_at": UPDATED,
        }

    async def final_acceptance(self, submission_id: str):
        async with self.database.sessions() as db:
            return await self.service.final(db, submission_id)

    async def test_candidate_schema_tracks_the_goal_without_leaking_between_turns(self):
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters

        from taskonaut.agent import builtin_definition_snapshot
        from taskonaut.agent_graph_contracts import AgentNode, ModelSelection
        from taskonaut.agent_graph_runtime import NodePolicy

        ctx = RunContext(deps=self.scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        capability = AcceptanceCapability(self.service)
        toolset = capability.get_toolset()
        name = "submit_acceptance_candidate"
        original, digest = builtin_definition_snapshot(name, [toolset], {})
        policy = NodePolicy(self.database)
        node = AgentNode(id="handoff", label="Handoff", selection=ModelSelection(model="test", effort=None),
                         outcomes=("submitted", "blocked"))
        policy.binding = AsyncMock(return_value=node)
        policy.permitted_tools = AsyncMock(return_value=[True])

        async def parameters():
            ctx.deps = replace(ctx.deps, graph=SimpleNamespace(node_id=node.id))
            request = ModelRequestContext(model=ctx.model, messages=[], model_settings=None,
                                          model_request_parameters=ModelRequestParameters(function_tools=[original]))
            projected = await policy.before_model_request(ctx, request)
            self.assertEqual(policy.permitted_tools.call_args.args[1], [original])
            self.assertEqual(builtin_definition_snapshot(name, [toolset], {})[1], digest)
            return projected.model_request_parameters.function_tools[0].parameters_json_schema

        delivery = await parameters()
        self.assertEqual(set(delivery["required"]), {"report", "evidence", "sha", "merge_request_iid"})
        self.assertEqual(delivery["properties"]["report"]["type"], "string")
        self.assertEqual(delivery["properties"]["evidence"]["items"]["type"], "string")
        self.assertNotIn("$defs", delivery)
        contract = self.scope.goal_contract
        for phase in ("research", "operation", "runtime", "runnable", "source"):
            terms = contract.terms.model_copy(update={"acceptance_phase": phase, "acceptance_policy": None})
            ctx.deps = replace(self.scope, goal_contract=contract.model_copy(update={"terms": terms}))
            schema = await parameters()
            fields = schema["properties"]
            self.assertEqual(set(fields), set(schema["required"]))
            self.assertNotIn("merge_request_iid", fields)
            self.assertEqual("sha" in fields, phase not in {"research", "operation"})
            if phase == "research":
                self.assertIn(fields["report"]["$ref"].split("/")[-1], schema["$defs"])
                self.assertEqual(fields["evidence"]["minItems"], 1)
            else:
                self.assertEqual(fields["report"]["type"], "string")
                self.assertNotIn("minItems", fields["evidence"])
        ctx.deps = replace(self.scope, goal_contract=None)
        self.assertEqual(await capability.prepare_tools(ctx, [original]), [])
        ctx.deps = self.scope
        self.assertEqual(await parameters(), delivery)

    async def test_source_reviewer_has_no_runtime_verification(self):
        await self.enable_external_decision()
        submission_id = await self.submit()
        reviewer_scope = await self.open_review(submission_id)
        ctx = RunContext(deps=reviewer_scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        capability = AcceptanceCapability(self.service)
        tools = await capability.get_toolset().get_tools(ctx)
        visible = await capability.prepare_tools(ctx, [tool.tool_def for tool in tools.values()])
        self.assertEqual({tool.name for tool in visible}, {
            "read_acceptance_material", "read_acceptance_git_file", "read_acceptance_git_tree",
            "submit_acceptance_opinion",
        })
        with self.assertRaisesRegex(PermissionError, "does not require runtime verification"):
            await self.service.runtime_material(reviewer_scope)

    async def test_source_reviewer_assignment_omits_runtime_requirement(self):
        await self.enable_external_decision()
        submission_id = await self.submit()
        await self.complete_origin()
        reviewer = await DelegationService(self.database).start_acceptance_review(submission_id)
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            self.assertEqual(dispatch.reviewer_session_id, reviewer)
            turn = await db.get(Turn, dispatch.reviewer_turn_id)
            prompt = self.security.unseal(turn.prompt).decode()
        self.assertIn("host_owner_direction", prompt)
        self.assertNotIn("read_acceptance_runtime_verification", prompt)

    async def test_source_reviewer_preserves_the_full_validated_reason(self):
        await self.enable_external_decision()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        ctx = RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage(),
                         run_id=scope.root_run_id, tool_call_id="opinion-1")
        toolset = AcceptanceCapability(self.service).get_toolset()
        tool = (await toolset.get_tools(ctx))["submit_acceptance_opinion"]
        args = {"outcome": "accepted", "covered_items": []}

        limit = ReviewOpinion.model_json_schema()["properties"]["reason"]["maxLength"]
        with self.assertRaises(ValidationError) as raised:
            tool.args_validator.validate_json(json.dumps({**args, "reason": "x" * (limit + 1)}))
        self.assertEqual(raised.exception.errors()[0]["type"], "string_too_long")
        self.assertEqual(tool.tool_def.parameters_json_schema["properties"]["reason"]["maxLength"], limit)

        pinned = await self.service.git_read(scope, FILE_PATH, tree=False, ctx=ctx)
        self.assertEqual(pinned["content"], FILE_TEXT)
        opinion = {**args, "reason": (
            "The supported languages define every new history message. Reloading after a failed read "
            "only refreshes the list and keeps the unsent draft intact without submitting it."
        )}
        validated = tool.args_validator.validate_json(json.dumps(opinion))
        result = await toolset.call_tool("submit_acceptance_opinion", validated, ctx, tool)
        self.assertEqual(result["status"], "pending_saved_answer")
        async with self.database.sessions() as db:
            record = await db.get(AcceptanceRecord, result["opinion_reference"])
            self.assertEqual((record.submission_id, record.kind), (submission_id, "opinion"))
            saved = json.loads(await self.service.objects.get(record.object_id))
            self.assertEqual(saved["opinion"], opinion)
        self.assertFalse(await self.service.advance(submission_id))
        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (0, 0))

    async def test_rejected_review_explains_why_publication_stopped(self):
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        await self.read_review_file(scope)
        await self.finish_review(scope, ReviewOpinion(outcome="changes_requested", reason="repair needed"))

        self.assertTrue(await self.service.advance(submission_id))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertEqual(self.transport.merge_calls, 0)
        self.assertEqual([gap.code for gap in decision.gaps], ["review_changes_requested"])
        self.assertEqual(decision.next_action, decision.gaps[0].next_action)

    async def test_accepted_review_still_rejects_unconfirmed_advisory_failure(self):
        await self.enable_advisory_ci()
        self.transport.allow_failure = True
        self.transport.job_status = "failed"
        submission_id = await self.prepare_reviewed_delivery()
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        decision = await self.final_acceptance(submission_id)
        self.assertFalse(decision.accepted)
        self.assertEqual([gap.code for gap in decision.gaps], ["acceptance_infrastructure_failed"])

    async def test_external_rejected_review_never_reads_or_waits_for_a_human_note(self):
        await self.enable_external_decision()
        submission_id = await self.submit()
        reviewer_scope = await self.open_review(submission_id)
        self.transport.notes = [self.decision_note("accepted")]
        self.assertFalse(await self.service.advance(submission_id))
        self.assertEqual(self.transport.note_reads, 0)
        with self.assertRaises(PermissionError):
            await self.service.external_decision(submission_id)
        await self.finish_review(reviewer_scope, ReviewOpinion(outcome="changes_requested", reason="source evidence is incomplete"))

        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (0, 0))
        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.pending)
        self.assertFalse(decision.accepted)
        gaps = {gap.code for gap in decision.gaps}
        self.assertIn("review_changes_requested", gaps)
        self.assertNotIn("external_decision_pending", gaps)

    async def test_external_note_accepts_exact_head_without_merge(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.state, self.transport.merge_calls), ("opened", 0))
        receipt = await self.external_record(submission_id, "receipt")
        assert receipt is not None
        self.assertEqual((receipt["decision"], receipt["source_sha"], receipt["pipeline_id"]),
                         ("accepted", HEAD, 11))
        self.assertEqual(receipt["note_id"], 1)
        self.assertTrue(receipt["note_url"].endswith("#note_1"))
        self.assertEqual(receipt["approvers"], [{"provider": "gitlab", "user_id": 42, "username": "reviewer"}])
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertIn(receipt["receipt_id"], decision.receipt_references)

    async def test_external_same_mr_head_ref_reaches_pending_without_a_note(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()

        observed = await self.service.external_decision(submission_id)

        self.assertEqual((observed["outcome"], observed["iid"], observed["pipeline_id"]), ("pending", 7, 11))
        self.assertEqual((observed["source_sha"], observed["source_branch"]), (HEAD, SOURCE_BRANCH))
        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (1, 0))

    async def test_external_does_not_read_notes_for_a_different_pipeline_ref(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        for ref in (SOURCE_BRANCH, "refs/merge-requests/8/head", "refs/merge-requests/7/merge"):
            with self.subTest(ref=ref):
                self.transport.pipeline_ref = ref
                observed = await self.service.external_decision(submission_id)
                self.assertEqual(observed["outcome"], "unverifiable")
        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (0, 0))

    async def test_external_foreign_note_stays_pending(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted", author=43)]

        self.assertFalse(await self.service.advance(submission_id))

        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (1, 0))
        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        async with self.database.sessions() as db:
            self.assertIsNone(await self.service.final(db, submission_id))
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            self.assertEqual(dispatch.state, "waiting_ci")
            self.assertIn("external_decision_pending", {gap["code"] for gap in json.loads(dispatch.summary)["gaps"]})

    async def test_external_note_for_another_head_never_accepts(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted", sha=NEW)]

        self.assertFalse(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 0)
        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        self.assertIsNone(await self.final_acceptance(submission_id))

    async def test_external_withdraw_overrides_an_older_accept(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [
            self.decision_note("withdrawn", note_id=2),
            self.decision_note("accepted", note_id=1),
        ]

        self.assertFalse(await self.service.advance(submission_id))

        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        self.assertEqual(self.transport.merge_calls, 0)

    async def test_external_machine_principal_never_decides(self):
        await self.enable_external_decision(approvers=((99, "taskonaut-machine"),))
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted", author=99)]

        self.assertTrue(await self.service.advance(submission_id))

        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("external_decision_machine_authority", [gap.code for gap in decision.gaps])

    async def test_external_writable_grant_with_approver_principal_blocks_before_reading(self):
        await self.enable_external_decision()
        await self.adopt_writable_grant()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (0, 0))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("external_decision_machine_authority", [gap.code for gap in decision.gaps])
        self.assertIsNone(await self.external_record(submission_id, "receipt"))

    async def test_external_accept_waits_for_required_ci(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]
        for status, expected in (("manual", "pending"), ("running", "running")):
            with self.subTest(status=status):
                self.transport.job_status = status
                self.assertFalse(await self.service.advance(submission_id))
                summary = await self.service.settlement(submission_id)
                self.assertTrue(summary.pending)
                self.assertIsNone(summary.decision_id)
                self.assertEqual({check.name: check.state for check in summary.required_checks}["test"], expected)
                self.assertIsNone(await self.external_record(submission_id, "receipt"))
        self.transport.job_status = "success"
        self.assertTrue(await self.service.advance(submission_id))
        receipt = await self.external_record(submission_id, "receipt")
        assert receipt is not None
        self.assertEqual(receipt["decision"], "accepted")

    async def test_external_temporary_read_waits_until_deadline(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes_error = ConnectorError("synthetic notes unavailable", status_code=503, dispatched=True)

        self.assertFalse(await self.service.advance(submission_id))

        self.transport.notes_error = None
        self.transport.notes = [self.decision_note("accepted")]
        self.assertTrue(await self.service.advance(submission_id))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertTrue(decision.accepted, decision.gaps)

    async def test_external_newer_same_sha_pipeline_never_proves_the_pinned_one(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]
        self.transport.observed_pipeline_id = 12

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 0)
        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("external_decision_pipeline_mismatch", [gap.code for gap in decision.gaps])

    async def test_external_withdrawn_changes_before_settlement_stays_pending(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes_sequence = [
            [self.decision_note("changes-requested", note_id=1)],
            [self.decision_note("withdrawn", note_id=2)],
        ]

        self.assertFalse(await self.service.advance(submission_id))

        self.assertEqual(self.transport.note_reads, 2)
        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        self.assertIsNone(await self.final_acceptance(submission_id))

    async def test_external_closed_mr_before_settlement_blocks(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]
        reads = {"count": 0}

        def close_after_second_read():
            reads["count"] += 1
            if reads["count"] == 2:
                self.transport.state = "closed"

        self.transport.on_notes_read = close_after_second_read

        self.assertTrue(await self.service.advance(submission_id))

        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("external_decision_unverifiable", [gap.code for gap in decision.gaps])

    async def test_external_transient_writable_user_on_final_reread_stays_pending(self):
        await self.enable_external_decision()
        await self.adopt_writable_grant("git-flaky")
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]
        self.transport.user_fail_at = 4

        self.assertFalse(await self.service.advance(submission_id))

        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        self.transport.user_fail_at = None
        self.assertTrue(await self.service.advance(submission_id))
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertTrue(decision.accepted, decision.gaps)

    async def test_external_decision_receipt_is_public_evidence(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]

        self.assertTrue(await self.service.advance(submission_id))

        receipt = await self.external_record(submission_id, "receipt")
        assert receipt is not None
        from taskonaut.acceptance_evidence import KINDS, public_record

        self.assertIn("external_decision", KINDS)
        public = public_record("external_decision", receipt)
        self.assertEqual(public["note_url"], receipt["note_url"])
        self.assertEqual((public["note_id"], public["decision"], public["pipeline_id"]), (1, "accepted", 11))
        self.assertEqual(public["approvers"], [{"provider": "gitlab", "user_id": 42, "username": "reviewer"}])

    async def test_external_changes_requested_never_accepts(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("changes-requested")]

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 0)
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("external_decision_changes_requested", [gap.code for gap in decision.gaps])

    async def test_external_approval_of_stale_head_never_accepts(self):
        await self.enable_external_decision()
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.notes = [self.decision_note("accepted")]
        self.transport.mr_sha, self.transport.source_head = NEW, NEW

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual(self.transport.merge_calls, 0)
        decision = await self.final_acceptance(submission_id)
        assert decision is not None
        self.assertFalse(decision.accepted)
        self.assertIn("external_decision_unverifiable", [gap.code for gap in decision.gaps])

    async def test_old_candidate_replays_without_rewriting_origin_or_review(self):
        await self.enable_external_decision()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        await self.read_and_accept(scope)
        original_load = self.service.load

        async def old_load(db, current_id):
            row, value = await original_load(db, current_id)
            subject = value.candidate.subject
            if isinstance(subject, DeliverySubject):
                value = value.model_copy(update={"candidate": value.candidate.model_copy(update={
                    "subject": subject.model_copy(update={"web_url": None}),
                })})
            return row, value

        with patch.object(self.service, "load", new=old_load):
            async with self.database.sessions.begin() as db:
                row, value = await self.service.load(db, submission_id)
                origin = await db.get(Turn, row.turn_id)
                assert origin is not None
                origin_value = {
                    "candidate": value.candidate.model_dump(mode="json"),
                    "input_id": row.input_id,
                    "answer_fingerprint": origin.result_fingerprint,
                    "implementers": [item.model_dump() for item in value.implementers],
                }
                origin_value["candidate"]["subject"].pop("web_url", None)
                await self.service.record(db, submission_id, "origin", row.turn_id, origin_value)
                review, _opinion, fingerprint = await self.service.assigned_review(db, submission_id)
                old_receipt = review.model_dump(mode="json")
                old_receipt.pop("judgments", None)
                old_receipt["candidate"]["subject"].pop("web_url", None)
                await self.service.record(db, submission_id, "review", review.reviewer.session_id, {
                    "receipt": old_receipt, "answer_fingerprint": fingerprint,
                })
                origin_record = await db.get(AcceptanceRecord, identity(submission_id, "origin", row.turn_id))
                review_record = await db.get(
                    AcceptanceRecord, identity(submission_id, "review", review.reviewer.session_id),
                )
                assert origin_record is not None and review_record is not None
                seeded = origin_record.object_id, review_record.object_id
            self.transport.notes = [self.decision_note("accepted")]

            self.assertTrue(await self.service.advance(submission_id))

            summary = await self.final_acceptance(submission_id)
            assert summary is not None
            self.assertTrue(summary.accepted, summary.gaps)
            async with self.database.sessions() as db:
                origin_record = await db.get(AcceptanceRecord, identity(submission_id, "origin", "turn"))
                review_record = await db.get(AcceptanceRecord, identity(submission_id, "review", "reviewer"))
                assert origin_record is not None and review_record is not None
                self.assertEqual((origin_record.object_id, review_record.object_id), seeded)
                origin_value = json.loads(await self.service.objects.get(origin_record.object_id))
                review_value = json.loads(await self.service.objects.get(review_record.object_id))
        self.assertNotIn("web_url", origin_value["candidate"]["subject"])
        self.assertNotIn("web_url", review_value["receipt"]["candidate"]["subject"])
        self.assertNotIn("judgments", review_value["receipt"])
        self.assertEqual(review_value["receipt"]["outcome"], "accepted")

    async def test_saved_host_merge_policy_keeps_its_contract(self):
        saved = DeliveryAcceptancePolicy.model_validate({
            "kind": "delivery", "grant_id": "grant", "project_id": "1",
            "target_branch": TARGET_BRANCH, "pipeline_source": PIPELINE_SOURCE,
            "expected_target_protected": True, "extra_required_checks": ["extra"],
        })

        self.assertIsNone(saved.external_decision)
        self.assertNotIn("structured_review", saved.model_dump(mode="json"))
        self.database.goals.bind_targets(
            self.terms.model_copy(update={"acceptance_policy": saved}), "session", self.scope.grants,
        )

    def test_absent_structured_review_keeps_the_goal_request_identity(self):
        common = {
            "kind": "delivery", "grant_id": "grant", "project_id": "1",
            "target_branch": TARGET_BRANCH, "pipeline_source": PIPELINE_SOURCE,
            "expected_target_protected": True, "extra_required_checks": ["extra"],
        }
        implicit = DeliveryAcceptancePolicy.model_validate(common)
        explicit = DeliveryAcceptancePolicy.model_validate({**common, "structured_review": None})
        first = NewMessage(
            prompt="goal", request_key="same", engineering_contract=self.terms.model_copy(
                update={"acceptance_policy": implicit},
            ),
        )
        second = NewMessage(
            prompt="goal", request_key="same", engineering_contract=self.terms.model_copy(
                update={"acceptance_policy": explicit},
            ),
        )
        self.assertEqual(first.request_fingerprint(goal=True), second.request_fingerprint(goal=True))

    def test_structured_review_opinion_derives_one_overall_outcome(self):
        with self.assertRaisesRegex(ValueError, "must follow"):
            ReviewOpinion(outcome="accepted", reason="ignored", judgments=self.judgments(product="changes_requested"))
        with self.assertRaisesRegex(ValueError, "exactly one technical and one product"):
            ReviewOpinion(outcome="accepted", reason="ignored", judgments=(self.judgments()[0],))
        self.assertEqual(
            ReviewJudgment(area="technical", verdict="accepted", rationale="  observed change  ").rationale,
            "observed change",
        )
        with self.assertRaisesRegex(ValueError, "nonblank"):
            ReviewJudgment(area="technical", verdict="accepted", rationale="   ")

    async def test_structured_review_refuses_caller_verdicts(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)

        with self.assertRaisesRegex(ValueError, "verdicts come from"):
            await self.service.opinion(
                scope, ReviewOpinion(outcome="accepted", reason="The change looks sufficient.",
                                     judgments=self.judgments()), input_id="review",
            )

        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(AcceptanceRecord, identity(submission_id, "opinion", "review")))
        self.assertFalse(await self.service.advance(submission_id))
        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (0, 0))

    async def start_synthetic_decision_broker(self):
        gateway, key = "https://gateway.test/v1", "synthetic-virtual-key"
        model = "typesafe/jev-1.14.0"
        route = InferenceRoute(alias="jev", model=model, transport="litellm", protocol="decisions",
                               decision_bound=DecisionBound(
                                   gateway_sha256=gateway_scope(gateway), key_sha256=hashlib.sha256(key.encode()).hexdigest(),
                                   model=model, response_model="jev-1.14.0", max_input_tokens=65536,
                                   evidence="https://gateway.test/models",
                               ))
        self.settings.gateway_url, self.settings.gateway_key = gateway, SecretStr(key)
        self.settings.model_routes.append(route)
        self.settings.provision_models(("test", model))
        self.settings.inference_budget = InferenceBudget(
            max_cost_usd=Decimal(10), max_input_tokens=131072, request_bytes=131072,
            tariffs=(RouteTariff(alias="jev", input_usd_per_million=Decimal("0.042"),
                                output_usd_per_million=Decimal(0)),),
        )
        service = ProductInferenceService(self.database, SimpleNamespace(
            taskonaut_separate_broker=False, taskonaut_runtime_role="broker", litellm_api_base=gateway,
            litellm_api_key=key, max_concurrent_model_requests=1, max_agent_iterations=0,
        ), None)
        service.started = True
        service.verify_gateway_model = AsyncMock()
        service.slots = SimpleNamespace(
            capacity=1, acquire=AsyncMock(return_value=object()), release_async=AsyncMock(),
            ownership=lambda: (1, datetime.now(UTC).isoformat()),
        )
        self.database.product_inference = service
        async with self.database.engine.begin() as connection:
            real = (await connection.get_raw_connection()).driver_connection
            await real.create_function("hashtextextended", 2, lambda _text, _seed: 1)
            await real.create_function("pg_advisory_xact_lock", 1, lambda _lock: 1)

    def test_review_reasons_are_specific_to_the_assessed_area(self):
        from pydantic_ai.models.decision import ChoiceAnswer

        def answer(choice):
            return ChoiceAnswer(choice=choice, confidence=1.0, probabilities={choice: 1.0})

        response = SimpleNamespace(
            model_name="judge", usage=SimpleNamespace(input_tokens=50, output_tokens=10),
            answers={"technical": answer("missing_test"), "product": answer("accepted")},
        )
        bound = SimpleNamespace(response_identity="judge", permits_usage=lambda *_: True)
        technical, product = self.service._require_review_decision(response, bound)
        self.assertEqual(technical.verdict, "changes_requested")
        self.assertEqual(technical.rationale, REVIEW_QUESTIONS["technical"][1]["missing_test"])
        self.assertEqual(product.verdict, "accepted")
        response.answers["product"] = answer("missing_test")
        with self.assertRaises(ValueError):
            self.service._require_review_decision(response, bound)

    async def test_structured_review_pins_git_bytes_and_meters_one_decision(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        await self.start_synthetic_decision_broker()
        opinion = ReviewOpinion(outcome="changes_requested", reason="Unauthenticated model note.")
        with self.assertRaisesRegex(PermissionError, "requires a pinned Git observation"):
            await self.service.opinion(scope, opinion, input_id="review")
        await self.read_review_file(scope)
        sent = []

        async def decide(_transport, request):
            sent.append(json.loads(request.content))
            answers = [{
                "type": "choice", "name": area, "choice": "accepted", "confidence": 0.9,
                "probabilities": [
                    {"value": key, "probability": 0.9 if key == "accepted" else 0.1 / (len(choices) - 1)}
                    for key in choices
                ],
            } for area, (_, choices) in REVIEW_QUESTIONS.items()]
            payload = {"answers": answers, "model": "jev-1.14.0", "usage": {
                "input_tokens": 100, "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
                "output_tokens": 31, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 131,
            }}
            return httpx2.Response(200, headers={
                "content-type": "application/json", "x-litellm-response-cost": "0.0000042",
            }, stream=httpx2.ByteStream(json.dumps(payload).encode()))

        with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", decide):
            await self.service.opinion(scope, opinion, input_id="review")
            with self.assertRaisesRegex(PermissionError, "evidence is closed"):
                await self.read_review_file(scope, "src/second.py")
            async with self.database.sessions() as db:
                dispatch = await db.get(AcceptanceDispatch, submission_id)
                assert dispatch is not None
                judge = replace(scope, model="jev")
                key = self.service.review_decision_identity(submission_id, scope.turn_id)
                forged = {**sent[0], "input": sent[0]["input"].replace(HEAD, NEW)}
                with self.assertRaisesRegex(PermissionError, "does not match the retained material"):
                    await self.service.authorize_review_decision(db, judge, dispatch, forged, key, 1)
                with self.assertRaisesRegex(PermissionError, "not the assigned operation"):
                    await self.service.authorize_review_decision(db, judge, dispatch, sent[0], key, 2)
                await self.service.authorize_review_decision(
                    db, judge, dispatch, sent[0], key + ":retry:test", 1,
                )
            await self.finish_review(scope, opinion.model_copy(update={"reason": "A different Flash note."}))
        self.assertEqual(len(sent), 1)
        wire = sent[0]
        self.assertEqual([x["name"] for x in wire["questions"]], ["technical", "product"])
        state = json.loads(wire["input"])
        self.assertEqual(state["candidate"]["subject"]["sha"], HEAD)
        self.assertEqual(state["git_observations"][0]["result"]["content"], FILE_TEXT)
        self.assertNotIn(opinion.reason, wire["input"])
        async with self.database.sessions() as db:
            charges = (await db.scalars(select(ProductInferenceRequest))).all()
            self.assertEqual(len(charges), 1)
            self.assertEqual((charges[0].model, charges[0].cost_source), ("jev", "response_header"))
            self.assertEqual(Decimal(charges[0].cost_usd), Decimal("0.0000042"))
        self.assertFalse(await self.service.advance(submission_id))
        pending = await self.service.settlement(submission_id)
        self.assertEqual([gap.code for gap in pending.gaps], ["external_decision_pending"])
        self.assertIsNone(pending.decision_id)
        self.assertEqual([(item.area, item.verdict) for item in pending.review_judgments],
                         [("technical", "accepted"), ("product", "accepted")])
        self.assertEqual(self.transport.merge_calls, 0)

    async def test_structured_decision_keeps_decisions_route_with_reviewer_selection(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        scope.acceptance_review = AcceptanceReviewSelection.model_validate({
            "primary": {"model": self.settings.default_model, "effort": "low"},
        })
        await self.start_synthetic_decision_broker()
        await self.read_review_file(scope)
        sent = []

        async def decide(_transport, request):
            sent.append(json.loads(request.content))
            answers = [{
                "type": "choice", "name": area, "choice": "accepted", "confidence": 0.9,
                "probabilities": [
                    {"value": key, "probability": 0.9 if key == "accepted" else 0.1 / (len(choices) - 1)}
                    for key in choices
                ],
            } for area, (_, choices) in REVIEW_QUESTIONS.items()]
            payload = {"answers": answers, "model": "jev-1.14.0", "usage": {
                "input_tokens": 100, "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
                "output_tokens": 31, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 131,
            }}
            return httpx2.Response(200, headers={
                "content-type": "application/json", "x-litellm-response-cost": "0.0000042",
            }, stream=httpx2.ByteStream(json.dumps(payload).encode()))

        with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", decide):
            judgments = await self.service.review_decision(scope, submission_id, input_id="review")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["model"], "typesafe/jev-1.14.0")
        self.assertEqual([(item.area, item.verdict) for item in judgments], [
            ("technical", "accepted"), ("product", "accepted"),
        ])

    async def test_structured_review_negative_part_is_failed_without_human_note(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        await self.read_and_accept(scope, self.judgments(product="changes_requested"))
        self.transport.notes = [self.decision_note("accepted")]

        self.assertTrue(await self.service.advance(submission_id))

        self.assertEqual((self.transport.note_reads, self.transport.merge_calls), (0, 0))
        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        summary = await self.final_acceptance(submission_id)
        assert summary is not None
        self.assertFalse(summary.accepted)
        self.assertIn("review_changes_requested", [gap.code for gap in summary.gaps])
        self.assertEqual(
            [(item.area, item.verdict) for item in summary.review_judgments],
            [("technical", "accepted"), ("product", "changes_requested")],
        )

    async def test_structured_review_needs_the_exact_head_human_decision(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        await self.read_and_accept(scope, self.judgments())

        self.assertFalse(await self.service.advance(submission_id))
        self.assertIsNone(await self.final_acceptance(submission_id))
        pending = await self.service.settlement(submission_id)
        self.assertTrue(pending.pending)
        self.assertIsNone(pending.decision_id)
        self.assertEqual([gap.code for gap in pending.gaps], ["external_decision_pending"])
        self.assertEqual(pending.review_judgments, self.judgments())
        self.assertEqual([(check.name, check.state) for check in pending.required_checks],
                         [("extra", "success"), ("test", "success")])
        self.assertEqual(self.transport.merge_calls, 0)
        self.transport.notes = [self.decision_note("accepted")]
        self.assertTrue(await self.service.advance(submission_id))

        receipt = await self.external_record(submission_id, "receipt")
        assert receipt is not None
        self.assertEqual((receipt["source_sha"], receipt["pipeline_id"]), (HEAD, 11))
        summary = await self.final_acceptance(submission_id)
        assert summary is not None
        self.assertTrue(summary.accepted, summary.gaps)
        subject = summary.candidate.subject
        self.assertIsInstance(subject, DeliverySubject)
        assert isinstance(subject, DeliverySubject)
        self.assertEqual((subject.iid, subject.sha, subject.pipeline_id), (7, HEAD, 11))
        self.assertEqual(subject.web_url, "https://gitlab.example/p/-/merge_requests/7")
        self.assertEqual(
            [(item.name, item.state) for item in summary.required_checks],
            [("extra", "success"), ("test", "success")],
        )
        self.assertEqual(
            [(item.area, item.verdict) for item in summary.review_judgments],
            [("technical", "accepted"), ("product", "accepted")],
        )

    async def test_structured_review_note_for_another_head_never_accepts(self):
        await self.enable_structured_review()
        submission_id = await self.submit()
        scope = await self.open_review(submission_id)
        await self.read_and_accept(scope, self.judgments())
        self.transport.notes = [self.decision_note("accepted", sha=NEW)]

        self.assertFalse(await self.service.advance(submission_id))

        self.assertIsNone(await self.external_record(submission_id, "receipt"))
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            summary = json.loads(dispatch.summary)
        self.assertIn("external_decision_pending", [gap["code"] for gap in summary["gaps"]])
        self.assertEqual(
            [(item["area"], item["verdict"]) for item in summary["review_judgments"]],
            [("technical", "accepted"), ("product", "accepted")],
        )


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL DSN not provided")
class ReviewedDeliveryPostgresTests(ReviewedDelivery):
    async def test_host_merge_continuation_fits_native_postgres_turn_id(self):
        from sqlalchemy.ext.asyncio import create_async_engine

        schema = f"reviewed_merge_{uuid4().hex}"
        url = os.environ["TASKONAUT_TEST_POSTGRES"].replace("postgresql://", "postgresql+asyncpg://", 1)
        admin = create_async_engine(url)

        async def drop_schema():
            async with admin.begin() as connection:
                await connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')

        self.addAsyncCleanup(admin.dispose)
        async with admin.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        self.addAsyncCleanup(drop_schema)
        await self.initialize_delivery(database_url=url, database_schema=schema)
        await self.assert_pinned_delivery_merges()
        async with self.database.sessions() as db:
            continuation = await db.scalar(select(Turn).where(Turn.workflow_id.like("delivery-merge:%")))
            assert continuation is not None
            self.assertEqual(str(UUID(continuation.id)), continuation.id)
