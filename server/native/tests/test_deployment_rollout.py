import copy
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from taskonaut.acceptance_contracts import DeploymentSubject
from taskonaut.acceptance_models import AcceptanceDispatch
from taskonaut.contracts import Grant
from taskonaut.deployment_rollout import RolloutImageMismatch, RolloutTarget, inspect_rollout, observe_rollout
from taskonaut.models import Turn

DIGEST = "registry.example/app@sha256:" + "a" * 64
TARGET = {"namespace": "team", "deployment": "app", "container": "server", "digest_ref": DIGEST}


def deployment():
    obj = {"apiVersion": "apps/v1", "kind": "Deployment",
           "metadata": {"name": "app", "namespace": "team", "uid": "uid-1", "generation": 2, "resourceVersion": "12"},
           "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "app", "tier": "web"}}},
           "status": {"observedGeneration": 2, "replicas": 2, "updatedReplicas": 2,
                      "readyReplicas": 2, "availableReplicas": 2}}
    return {"namespace": "team", "kind": "deployment", "name": "app", "status_code": 200,
            "resource_version": "12", "object": obj}


def pod(name):
    return {"name": name, "ready": True, "terminating": False, "phase": "Running",
            "selector_labels": {"app": "app", "tier": "web"},
            "containers": [{"name": "server", "ready": True, "image_id": DIGEST}]}


def listing():
    return {"namespace": "team", "kind": "pod", "status_code": 200, "projection": "pod_status",
            "complete": True, "resource_version": "13", "count": 2, "items": [pod("app-b"), pod("app-a")]}


class RolloutTests(unittest.IsolatedAsyncioTestCase):
    async def observe(self, first=None, rows=None, last=None, target=None):
        first = deployment() if first is None else first
        rows = listing() if rows is None else rows
        last = copy.deepcopy(first) if last is None else last
        calls = []
        async def read(operation, arguments):
            calls.append((operation, copy.deepcopy(arguments)))
            return [first, rows, last][len(calls) - 1]
        result = await observe_rollout(read, **(target or TARGET))
        return result, calls

    async def test_complete_receipt_and_canonical_calls(self):
        result, calls = await self.observe()
        self.assertEqual(result, TARGET | {"deployment_uid": "uid-1", "generation": 2, "pods": ["app-a", "app-b"]})
        self.assertEqual([call[0] for call in calls], ["kubernetes_get", "kubernetes_list", "kubernetes_get"])
        self.assertEqual(calls[1][1], {"namespace": "team", "kind": "pod", "label_selector": "app=app,tier=web",
                                      "pod_status": {"container": "server"}})

    async def test_wrong_target_rejected_before_list(self):
        first = deployment()
        first["object"]["metadata"]["namespace"] = "other"
        calls = []
        async def read(op, args):
            calls.append(op)
            return first
        with self.assertRaises(ValueError):
            await observe_rollout(read, **TARGET)
        self.assertEqual(calls, ["kubernetes_get"])

    async def test_deployment_conditions(self):
        changes = [
            ("metadata", "uid", ""), ("metadata", "generation", 0), ("metadata", "deletionTimestamp", "now"),
            ("spec", "paused", True), ("spec", "replicas", 0), ("spec", "selector", {"matchLabels": {}}),
            ("spec", "selector", {"matchLabels": {"app": "app"}, "matchExpressions": [{"key": "x"}]}),
            ("spec", "selector", {"matchLabels": {"app": "x,y"}}),
            ("status", "observedGeneration", 1), ("status", "updatedReplicas", 1),
            ("status", "availableReplicas", 1), ("status", "readyReplicas", 1),
            ("status", "replicas", 3), ("status", "unavailableReplicas", 1),
        ]
        for section, key, value in changes:
            with self.subTest(section=section, key=key, value=value):
                first = deployment()
                first["object"][section][key] = value
                with self.assertRaises(ValueError):
                    await self.observe(first=first)

    async def test_partial_and_bad_pods(self):
        cases = []
        for field, value in [("complete", False), ("count", 1), ("namespace", "other"), ("projection", "other")]:
            rows = listing()
            rows[field] = value
            cases.append(rows)
        for field, value in [("name", "app-a"), ("ready", False), ("terminating", True), ("phase", "Pending"),
                             ("selector_labels", {"app": "app"}), ("selector_labels", {"app": "app", "tier": "db"})]:
            rows = listing()
            rows["items"][0][field] = value
            cases.append(rows)
        for field, value in [("name", "other"), ("ready", False), ("image_id", "sha256:" + "a" * 64),
                             ("image_id", "registry.example/other@sha256:" + "a" * 64)]:
            rows = listing()
            rows["items"][0]["containers"][0][field] = value
            cases.append(rows)
        for rows in cases:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                await self.observe(rows=rows)

    async def test_changed_deployment_and_wrong_digest(self):
        last = deployment()
        last["object"]["metadata"]["resourceVersion"] = last["resource_version"] = "14"
        with self.assertRaises(ValueError):
            await self.observe(last=last)
        with self.assertRaises(ValueError):
            await self.observe(target=TARGET | {"digest_ref": "sha256:" + "a" * 64})

    async def test_only_valid_different_image_is_a_mismatch(self):
        for image, error in (("registry.example/other@sha256:" + "b" * 64, RolloutImageMismatch),
                             ("sha256:" + "b" * 64, ValueError), (None, ValueError)):
            rows = listing()
            rows["items"][0]["containers"][0]["image_id"] = image
            with self.subTest(image=image), self.assertRaises(error) as caught:
                await self.observe(rows=rows)
            self.assertEqual(type(caught.exception), error)

    async def test_canonical_kubernetes_adapter(self):
        from app.kubernetes_operations import Kubernetes, KubernetesResult
        from native.tests.test_infrastructure_operations import (
            Credentials,
            KubernetesTransport,
            adapter_call,
            kubernetes_credentials,
        )

        obj = deployment()["object"]
        raw_pods = [{"kind": "Pod", "metadata": {"name": name, "namespace": "team",
                                                "labels": {"app": "app", "tier": "web", "extra": "ignored"}},
                     "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "server", "ready": True, "imageID": DIGEST}]}}
                    for name in ("app-b", "app-a")]
        bodies = [obj, {"kind": "PodList", "metadata": {"resourceVersion": "13"}, "items": raw_pods}, obj]
        transport = KubernetesTransport([KubernetesResult(200, json.dumps(body).encode()) for body in bodies])
        adapter = Kubernetes(Credentials(kubernetes_credentials(namespaces=("team",))))
        async def read(operation, arguments):
            return await adapter_call(adapter, operation, arguments)
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            result = await observe_rollout(read, **TARGET)
        self.assertEqual(result["pods"], ["app-a", "app-b"])
        self.assertEqual(transport.params[1], {"labelSelector": "app=app,tier=web"})
        for labels in (None, {"tier": "web"}, {"app": "other", "tier": "web"}):
            raw_pods[1]["metadata"]["labels"] = labels
            transport = KubernetesTransport([KubernetesResult(200, json.dumps(body).encode()) for body in bodies])
            with (self.subTest(labels=labels), patch("app.kubernetes_operations._TRANSPORT", transport),
                  self.assertRaisesRegex(ValueError, "Rollout observation")):
                await observe_rollout(read, **TARGET)


class OperatorRolloutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = RolloutTarget(
            session_id="session", submission_id="1" * 64, manifest_digest="2" * 64, artifact_digest="3" * 64,
            grant_id="read", grant_revision=3, namespace="team", deployment="app", container="server",
            commit_path=("revision",), image_path=("outputs", 0, "image"),
        )
        grant = Grant("read", "kubernetes", 3, "", read_only=True)
        source = SimpleNamespace(value=SimpleNamespace(scope=SimpleNamespace(grants=[grant])))
        producer = SimpleNamespace(source_sha="a" * 40, job_id=11, pipeline_id=7)
        raw = json.dumps({"revision": producer.source_sha, "outputs": [{"image": DIGEST}]}).encode()
        module = "taskonaut.deployment_rollout."
        self.enterContext(patch(module + "confirmed_direct_source_review_settlement", return_value=source))
        self.enterContext(patch(module + "require_current_review"))
        self.artifact = self.enterContext(patch(module + "require_review_artifact", return_value=(producer, raw)))
        self.service = MagicMock()
        db = self.service.database
        db.sessions.return_value.__aenter__.return_value.get = AsyncMock(return_value=SimpleNamespace(status="complete"))
        db.goals.saved_actor = AsyncMock(return_value=SimpleNamespace(id="owner"))
        db.resolve_grants = AsyncMock(return_value=[grant])
        self.connections = db.product_connections
        self.connections.instance_id_for_grant = AsyncMock(return_value="cluster")
        self.connections.credentials_for_grant = AsyncMock(return_value={"namespace": "team"})
        self.read = AsyncMock(side_effect=[deployment(), listing(), deployment()])

        async def execute(operation, *, authorize, recheck):
            self.assertTrue(recheck)
            await authorize()
            return await operation(SimpleNamespace(kubernetes=SimpleNamespace(call=self.read)))

        self.connections.execution.call = AsyncMock(side_effect=execute)

    async def test_preflight_observes_pinned_producer_without_accepting_behavior(self):
        result = await inspect_rollout(self.service, self.target)
        self.assertEqual(result["source_sha"], "a" * 40)
        self.assertEqual(result["rollout"]["digest_ref"], DIGEST)
        self.assertEqual(self.read.await_count, 3)
        self.assertNotIn("behavior", result)
        self.service.record.assert_not_called()

    async def test_cli_dispatch_starts_and_closes_read_only_product_store(self):
        from taskonaut import deployment as cli
        from taskonaut.product_connections import ProductConnections
        from taskonaut.product_resources import ProductResources, _StoreProxy

        product = ProductResources.__new__(ProductResources)
        product.settings = SimpleNamespace(
            data_dir="unused", agent_model="unused", taskonaut_database_url="unused",
            taskonaut_database_schema="product", taskonaut_database_pool_size=5,
            taskonaut_runtime_role="worker",
        )
        product.objects = product.roles = MagicMock()
        product.files = SimpleNamespace()
        product.engine = SimpleNamespace(dispose=AsyncMock())
        product.store = None
        product.store_proxy = _StoreProxy(product)
        store = MagicMock()
        connection = store.connect.return_value.__enter__.return_value
        store.artifacts = object()
        connections = ProductConnections.__new__(ProductConnections)
        connections.store = product.store_proxy
        connections._connection_snapshot = MagicMock(return_value=("source", "connectors"))
        connections._grant_binding = MagicMock(return_value="cluster")
        self.connections.instance_id_for_grant.side_effect = connections.instance_id_for_grant
        runtime = SimpleNamespace(product=product, database=SimpleNamespace(acceptance=self.service))
        runtime.close = AsyncMock(side_effect=product.close)
        state = {"phase": "initialized", "revision": "revision"}
        values = {"TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_BUILD_SHA": "revision"}
        args = SimpleNamespace(command="inspect-rollout", timeout=10, target="target", target_sha256="hash")

        @asynccontextmanager
        async def lock(_values):
            yield

        async def source_io(fn, *args):
            return fn(*args)

        with (patch.object(cli, "read_state", return_value=state),
              patch.object(cli, "configuration", return_value=values),
              patch.object(cli.deployment_bootstrap, "installation_lock", lock),
              patch.object(cli.deployment_bootstrap, "verify", new_callable=AsyncMock) as verify,
              patch.object(cli.deployment_checks, "settings"),
              patch("taskonaut.product_config.load_product_config"),
              patch("taskonaut.runtime.Runtime", return_value=runtime),
              patch("taskonaut.runtime_operator.read_runtime_evidence", return_value=self.target.model_dump()),
              patch("app.db.Store", return_value=store) as store_factory,
              patch("app.db.database", side_effect=source_io),
              patch("taskonaut.product_connections.source_database", side_effect=source_io),
              patch("app.authentication.policy_in", return_value=SimpleNamespace(login_policy="local")),
              patch("app.authentication.readiness_in", return_value=(True, False)),
              patch("app.authentication.supported_modes", return_value={"local"})):
            result = await cli.dispatch(args, {})
            self.assertEqual(result["rollout"]["digest_ref"], DIGEST)
            self.assertEqual(self.read.await_count, 3)
            connection.begin_authority.assert_called()
            connections._grant_binding.assert_called_once()
            self.assertEqual(store_factory.call_args.kwargs["schema_mode"], "verify")
            self.assertEqual(store_factory.call_args.kwargs["database_pool_size"], 1)
            self.assertFalse(store_factory.call_args.kwargs["application_instance"])
            verify.assert_awaited_once()
            runtime.close.assert_awaited_once()
            store.close.assert_called_once()
            product.engine.dispose.assert_awaited_once()
            self.assertIsNone(product.store)

            store.close.reset_mock()
            runtime.close.reset_mock()
            product.engine.dispose.reset_mock()
            with (patch("app.authentication.policy_in", side_effect=ValueError("sensitive evidence")),
                  self.assertRaisesRegex(cli.InstallationError,
                                         "^Acceptance verification failed; inspect the installation and receipt\\.$")):
                await cli.dispatch(args, {})
            runtime.close.assert_awaited_once()
            store.close.assert_called_once()
            product.engine.dispose.assert_awaited_once()
            self.assertIsNone(product.store)

            rows = listing()
            rows["items"][0]["containers"][0]["image_id"] = "registry.example/other@sha256:" + "b" * 64
            self.read.side_effect = [deployment(), rows]
            with self.assertRaisesRegex(cli.InstallationError,
                                        "^Rollout image does not match the producer image\\.$"):
                await cli.dispatch(args, {})
            self.assertIsNone(product.store)
            self.assertEqual(store.close.call_count, 2)

    async def test_grant_changed_before_result(self):
        self.service.database.resolve_grants.side_effect = [self.service.database.resolve_grants.return_value, []]
        with self.assertRaisesRegex(PermissionError, "grant changed"):
            await inspect_rollout(self.service, self.target)
        self.assertEqual(self.read.await_count, 3)

    async def test_foreign_target_or_unbound_image_not_read(self):
        for change in ({"grant_id": "other"}, {"grant_revision": 4}, {"commit_path": ("outputs", 0, "image")},
                       {"image_path": ("outputs", -1, "image")}, {"image_path": ("outputs", 0)}):
            with self.subTest(change=change), self.assertRaises((ValueError, PermissionError)):
                await inspect_rollout(self.service, self.target.model_copy(update=change))
        self.connections.credentials_for_grant.assert_not_awaited()

    def pending_review(self):
        self.target = self.target.model_copy(update={"runtime_submission_id": "4" * 64})
        db = self.service.database
        grant = db.resolve_grants.return_value[0]
        actor = SimpleNamespace(id="owner")
        db.goals.saved_actor.return_value = actor
        db.allowed_session = AsyncMock(return_value=SimpleNamespace(
            owner_id="owner", visibility="private", surface="web", deleted=False, archived=False,
        ))
        terms = SimpleNamespace(
            review_completion=SimpleNamespace(submission_id=self.target.submission_id),
            deployment=SimpleNamespace(target="prod", source_sha="a" * 40,
                                       manifest_digest=self.target.manifest_digest,
                                       artifact_digest=self.target.artifact_digest),
            allowed_targets=("grant:read",), allowed_effects=("read",), acceptance_phase="runtime",
            expired=lambda now: False,
        )
        contract = SimpleNamespace(terms=terms, session_id="session", generation=2)
        scope = SimpleNamespace(actor_id="owner", session_id="session", visibility="private", surface="web",
                                goal_contract=contract, goal_generation=2, grants=[grant])
        subject = DeploymentSubject(target="prod", source_sha="a" * 40,
                                    manifest_digest=self.target.manifest_digest,
                                    artifact_digest=self.target.artifact_digest)
        value = SimpleNamespace(scope=scope, candidate=SimpleNamespace(
            generation=2, session_id="session", phase="runtime", subject=subject), implementers=[])
        row = SimpleNamespace(id=self.target.runtime_submission_id, session_id="session", generation=2)
        db.acceptance.load = AsyncMock(return_value=(row, value))
        db.acceptance.check = AsyncMock(return_value=SimpleNamespace())
        db.acceptance.check_review_consistency = AsyncMock()
        dispatch = SimpleNamespace(state="reviewing", reviewer_session_id="reviewer", reviewer_turn_id="turn")
        reviewer = SimpleNamespace(session_id="reviewer", status="waiting")
        session = db.sessions.return_value.__aenter__.return_value
        async def get(model, key, **kwargs):
            return {AcceptanceDispatch: dispatch, Turn: reviewer}[model]
        session.get = AsyncMock(side_effect=get)
        source = SimpleNamespace(value=SimpleNamespace(scope=SimpleNamespace(grants=[grant])))
        self.enterContext(patch("taskonaut.deployment_rollout.review_completion_source",
                                return_value=(source, *self.artifact.return_value)))
        return terms, value, dispatch, reviewer

    async def test_pending_review_observation_is_linked_without_recording(self):
        self.pending_review()
        result = await inspect_rollout(self.service, self.target)
        self.assertEqual(result["runtime_submission_id"], "4" * 64)
        self.assertEqual((result["goal_generation"], result["reviewer_session_id"], result["reviewer_turn_id"]),
                         (2, "reviewer", "turn"))
        self.assertEqual(self.read.await_count, 3)
        self.service.database.acceptance.check.assert_awaited()
        self.artifact.assert_not_awaited()
        self.service.record.assert_not_called()
        self.assertNotIn("artifact_digest", result)

    async def test_pending_review_rejects_foreign_or_expired_authority(self):
        terms, value, dispatch, reviewer = self.pending_review()
        cases = [
            (terms, "review_completion", SimpleNamespace(submission_id="5" * 64)),
            (terms, "expired", lambda now: True),
            (terms, "allowed_targets", ()),
            (terms, "allowed_effects", ()),
            (terms, "acceptance_phase", "source"),
            (value.scope, "grants", []),
            (value.scope, "session_id", "foreign"),
            (value.candidate, "subject", value.candidate.subject.model_copy(update={"source_sha": "b" * 40})),
            (dispatch, "reviewer_session_id", "foreign"),
            (reviewer, "session_id", "foreign"),
            (reviewer, "status", "completed"),
            (value, "implementers", [SimpleNamespace(session_id="reviewer", principal_id="agent:reviewer")]),
        ]
        for obj, name, replacement in cases:
            original = getattr(obj, name)
            setattr(obj, name, replacement)
            with self.subTest(name=name), self.assertRaises(PermissionError):
                await inspect_rollout(self.service, self.target)
            setattr(obj, name, original)
        self.connections.credentials_for_grant.assert_not_awaited()

    async def test_assignment_changed_during_reads_is_refused(self):
        _, _, dispatch, _ = self.pending_review()
        async def execute(operation, *, authorize, recheck):
            await authorize()
            result = await operation(SimpleNamespace(kubernetes=SimpleNamespace(call=self.read)))
            dispatch.state = "pending"
            return result
        self.connections.execution.call.side_effect = execute
        with self.assertRaisesRegex(PermissionError, "authority changed"):
            await inspect_rollout(self.service, self.target)
        self.assertEqual(self.read.await_count, 3)

    async def test_stale_submission_check_fails_before_reads(self):
        self.pending_review()
        self.service.database.acceptance.check.side_effect = PermissionError("superseded")
        with self.assertRaisesRegex(PermissionError, "superseded"):
            await inspect_rollout(self.service, self.target)
        self.read.assert_not_awaited()

    async def test_live_authority_revoked_during_reads_is_refused(self):
        terms, _, _, _ = self.pending_review()
        async def execute(operation, *, authorize, recheck):
            await authorize()
            result = await operation(SimpleNamespace(kubernetes=SimpleNamespace(call=self.read)))
            terms.allowed_effects = ()
            return result
        self.connections.execution.call.side_effect = execute
        with self.assertRaisesRegex(PermissionError, "grant authority"):
            await inspect_rollout(self.service, self.target)
        self.assertEqual(self.read.await_count, 3)
