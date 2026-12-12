"""Admitted SSH, Kubernetes and API targets: exact scope, redaction, evidence."""

import base64
import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from app.api_operations import API, APIResult, HTTPTransport, VICTORIALOGS_INFERENCE_STREAM
from app.connector_errors import ConnectorError
from app.connectors import Connectors
from app.infrastructure_connections import VICTORIALOGS_QUERY_PATH, api_connection, redacted_input
from app.kubernetes_operations import Kubernetes, KubernetesResult
from app.ssh_operations import SSH, SSHResult
from pydantic import ValidationError

from taskonaut.connector_effects import MANUAL_RECONCILIATION_OPERATIONS, OPERATIONS, RECONCILIATION_READS
from taskonaut.product_connector_execution import CanonicalConnectorExecution

TOKEN = "fixture-token-value"
PRIVATE_KEY = (
    "-----BEGIN FIXTURE KEY-----\n"
    "fixture-private-key-material\n"
    "-----END FIXTURE KEY-----\n"
)
HOST_KEY = base64.b64encode(b"fixture-host-key").decode()
BODY_MARKER = "fixture-request-body"
INSTANCE = "11111111-1111-1111-1111-111111111111"


class Lifecycle:
    def __init__(self):
        self.events = []

    async def prepare(self, before, desired):
        self.events.append(("prepare", before, desired))

    async def acknowledge(self, value):
        self.events.append(("acknowledge", value))

    async def observe(self, outcome, basis, value):
        self.events.append(("observe", outcome, basis, value))

    def dump(self):
        return json.dumps(self.events, sort_keys=True)


def ssh_credentials(*hosts):
    targets = []
    for host in hosts:
        targets.append({
            "host": host, "port": 22, "username": "deploy",
            "private_key": PRIVATE_KEY,
            "known_hosts": f"{host} ssh-ed25519 {HOST_KEY}",
            "read_units": ["taskonaut.service"], "write_units": ["taskonaut.service"],
            "write_paths": ["/etc/taskonaut/config.env"],
        })
    return {"kind": "personal", "hosts": targets}


def kubernetes_credentials(namespaces=("team-a",), kinds=("deployment", "pod")):
    return {
        "kind": "personal", "api_server": "https://k8s.example", "token": TOKEN, "ca_pem": "",
        "namespaces": list(namespaces), "kinds": list(kinds),
    }


def api_credentials(paths=("/v1/status",)):
    return {"kind": "personal", "base_url": "https://api.example", "token": TOKEN, "paths": list(paths)}


class Credentials:
    def __init__(self, value):
        self.value = value
        self.reads = []

    async def credentials(self, instance_id):
        self.reads.append(instance_id)
        return self.value


async def adapter_call(adapter, name, arguments):
    """Invoke one adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


class SSHTransport:
    def __init__(self, results=()):
        self.calls = []
        self.results = list(results)

    async def run(self, target, argv, *, stdin, timeout, max_bytes):
        self.calls.append((target.host, argv, stdin))
        return self._next()

    def _next(self):
        item = self.results.pop(0) if self.results else SSHResult(0, b"", b"")
        if isinstance(item, Exception):
            raise item
        return item


class KubernetesTransport:
    def __init__(self, results=()):
        self.calls = []
        self.params = []
        self.results = list(results)

    async def request(self, connection, method, path, *, params, body, content_type, timeout, max_bytes):
        self.calls.append((method, path, body))
        self.params.append(params)
        item = self.results.pop(0) if self.results else KubernetesResult(200, b"{}")
        if isinstance(item, Exception):
            raise item
        return item


class APITransport:
    def __init__(self, results=()):
        self.calls = []
        self.results = list(results)

    async def request(self, connection, method, path, *, body, content_type, timeout, max_bytes):
        self.calls.append((method, path, body))
        item = self.results.pop(0) if self.results else APIResult(200, {}, b"{}")
        if isinstance(item, Exception):
            raise item
        return item


def kubernetes_object(name, resource_version, **extra):
    return KubernetesResult(200, json.dumps({
        "metadata": {"name": name, "resourceVersion": resource_version}, **extra,
    }).encode())


LOG_TARGET = {"namespace": "team-a", "name": "worker-1", "container": "server", "lines": 2}
LOG_SINCE = "2026-04-04T11:21:05Z"
LOG_PATH = "/api/v1/namespaces/team-a/pods/worker-1/log"
CRON_UID = "11111111-2222-4333-8444-555555555555"
JOB_UID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CRON_RUN = {"namespace": "team-a", "cronjob_name": "backup", "job_name": "backup-42"}


def cronjob_pair(*conditions):
    cron = {
        "apiVersion": "batch/v1", "kind": "CronJob",
        "metadata": {"namespace": "team-a", "name": "backup", "uid": CRON_UID, "resourceVersion": "31"},
        "spec": {"schedule": "13 22 * * 6", "timeZone": "Etc/UTC", "suspend": True, "jobTemplate": BODY_MARKER},
        "status": {"lastScheduleTime": "2026-04-04T22:13:00Z", "lastSuccessfulTime": "2026-04-04T22:17:00Z"},
    }
    job = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {
            "namespace": "team-a", "name": "backup-42", "uid": JOB_UID, "resourceVersion": "29",
            "ownerReferences": [{"apiVersion": "batch/v1", "kind": "CronJob", "name": "backup",
                                 "uid": CRON_UID, "controller": True, "blockOwnerDeletion": True}],
            "annotations": {"irrelevant": BODY_MARKER},
        },
        "spec": {"template": BODY_MARKER},
        "status": {"succeeded": 1, "conditions": list(conditions), "completionTime": "2026-03-28T22:14:00Z"},
    }
    return cron, job


class ExactTargetTests(unittest.IsolatedAsyncioTestCase):
    async def test_kubernetes_get_builds_the_granted_namespaced_path(self):
        transport = KubernetesTransport([kubernetes_object("api", "12"), kubernetes_object("worker-1", "4")])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            deployment = await adapter_call(adapter,
                "kubernetes_get", {"namespace": "team-a", "kind": "deployment", "name": "api"},
            )
            pod = await adapter_call(adapter,
                "kubernetes_get", {"namespace": "team-a", "kind": "pod", "name": "worker-1"},
            )
        self.assertEqual(
            [(method, path) for method, path, _ in transport.calls],
            [("GET", "/apis/apps/v1/namespaces/team-a/deployments/api"),
             ("GET", "/api/v1/namespaces/team-a/pods/worker-1")],
        )
        self.assertTrue(all(body is None for _, _, body in transport.calls))
        self.assertEqual(deployment["resource_version"], "12")
        self.assertEqual((pod["kind"], pod["name"]), ("pod", "worker-1"))

    async def test_live_service_routing_projects_only_the_exact_namespaced_object(self):
        value = {
            "apiVersion": "v1", "kind": "Service",
            "metadata": {"name": "api", "namespace": "team-a", "resourceVersion": "12",
                         "annotations": {"unrelated": BODY_MARKER}},
            "spec": {"type": "ClusterIP", "clusterIP": "10.0.0.1", "selector": {"app": "api"}, "ports": [
                {"name": "metrics", "port": 9090, "protocol": "TCP", "targetPort": 9090},
                {"name": "http", "port": 80, "protocol": "TCP", "targetPort": "http"},
            ]},
        }
        cases = [
            value, value | {"metadata": value["metadata"] | {"namespace": "team-b"}},
            value | {"kind": "Endpoints"}, value,
        ]
        transport = KubernetesTransport([KubernetesResult(200, json.dumps(x).encode()) for x in cases])
        adapter = Kubernetes(Credentials(kubernetes_credentials(kinds=("service", "pod"))))
        query = {"namespace": "team-a", "name": "api"}
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "kubernetes_service_routing", query)
            for _ in range(2):
                with self.assertRaises(ConnectorError):
                    await adapter_call(adapter, "kubernetes_service_routing", query)
            with self.assertRaises(ConnectorError):
                await adapter_call(adapter, "kubernetes_service_routing", query | {"namespace": "team-b"})
            with self.assertRaises(ValidationError):
                await adapter_call(adapter, "kubernetes_service_routing", query | {"kind": "pod"})
            full = await adapter_call(adapter, "kubernetes_get", query | {"kind": "service"})
        self.assertEqual(result, {
            "kind": "service", "namespace": "team-a", "name": "api", "resource_version": "12", "status_code": 200,
            "service_routing": {"type": "ClusterIP", "selector": {"app": "api"}, "ports": [
                {"name": "http", "port": 80, "protocol": "TCP", "targetPort": "http"},
                {"name": "metrics", "port": 9090, "protocol": "TCP", "targetPort": 9090},
            ]},
        })
        self.assertEqual(full["object"], value)
        self.assertEqual(transport.calls, [("GET", "/api/v1/namespaces/team-a/services/api", None)] * 4)

    async def cronjob_status(self, transport, query=CRON_RUN, *, kinds=("cronjob", "job")):
        adapter = Kubernetes(Credentials(kubernetes_credentials(kinds=kinds)))
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            return await adapter_call(adapter, "kubernetes_cronjob_run_status", query)

    async def test_cronjob_status_keeps_suspension_separate_from_the_owned_job_outcome(self):
        terminal = {"type": "Complete", "status": "True", "lastTransitionTime": "2026-03-28T22:14:00Z"}
        cron, job = cronjob_pair(terminal)
        job["metadata"]["ownerReferences"].append({"kind": "ConfigMap", "controller": False})
        transport = KubernetesTransport([KubernetesResult(200, json.dumps(x).encode()) for x in (cron, job)])
        result = await self.cronjob_status(transport, CRON_RUN | {
            "expected_cronjob_uid": CRON_UID, "expected_job_uid": JOB_UID,
        })
        self.assertEqual(transport.calls, [
            ("GET", "/apis/batch/v1/namespaces/team-a/cronjobs/backup", None),
            ("GET", "/apis/batch/v1/namespaces/team-a/jobs/backup-42", None),
        ])
        self.assertEqual(result, {
            "namespace": "team-a",
            "cronjob": {"name": "backup", "uid": CRON_UID, "resource_version": "31", "suspend": True,
                        "schedule": "13 22 * * 6", "time_zone": "Etc/UTC",
                        "last_schedule_at": "2026-04-04T22:13:00Z", "last_successful_at": "2026-04-04T22:17:00Z"},
            "job": {"name": "backup-42", "uid": JOB_UID, "resource_version": "29",
                    "owner": {"apiVersion": "batch/v1", "kind": "CronJob", "name": "backup",
                              "uid": CRON_UID, "controller": True},
                    "outcome": "complete",
                    "terminal_condition": {"type": "Complete", "status": "True",
                                           "transition_at": "2026-03-28T22:14:00Z"}},
        })

    async def test_cronjob_status_requires_both_granted_kinds_and_a_valid_pin_before_io(self):
        transport = KubernetesTransport()
        with self.assertRaises(ConnectorError):
            await self.cronjob_status(transport, kinds=("cronjob",))
        with self.assertRaises(ValidationError):
            await self.cronjob_status(transport, CRON_RUN | {"job_name": "../other"})
        with self.assertRaises(ValidationError):
            await self.cronjob_status(transport, CRON_RUN | {"expected_job_uid": None})
        self.assertEqual(transport.calls, [])

    async def test_cronjob_status_refuses_stale_cronjob_before_reading_job(self):
        cron, _ = cronjob_pair()
        transport = KubernetesTransport([KubernetesResult(200, json.dumps(cron).encode())])
        with self.assertRaisesRegex(ConnectorError, "batch object identity"):
            await self.cronjob_status(transport, CRON_RUN | {"expected_cronjob_uid": JOB_UID})
        self.assertEqual(len(transport.calls), 1)

    async def test_cronjob_status_refuses_replaced_job_even_with_the_same_owner(self):
        cron, job = cronjob_pair()
        transport = KubernetesTransport([KubernetesResult(200, json.dumps(x).encode()) for x in (cron, job)])
        with self.assertRaisesRegex(ConnectorError, "batch object identity"):
            await self.cronjob_status(transport, CRON_RUN | {"expected_job_uid": CRON_UID})
        self.assertEqual(len(transport.calls), 2)

    async def test_cronjob_status_keeps_http_metadata_without_provider_message(self):
        cron, _ = cronjob_pair()
        cron_result = KubernetesResult(200, json.dumps(cron).encode())
        body = json.dumps({"kind": "Status", "message": f"{BODY_MARKER} {TOKEN}"}).encode()
        for prefix, status, retryable in (([], 403, False), ([cron_result], 503, True)):
            transport = KubernetesTransport([*prefix, KubernetesResult(status, body)])
            with self.subTest(status=status):
                with self.assertRaises(ConnectorError) as error:
                    await self.cronjob_status(transport)
                self.assertEqual(str(error.exception), f"The Kubernetes API returned {status}.")
                self.assertEqual(error.exception.code, "provider_http_error")
                self.assertEqual(error.exception.status_code, status)
                self.assertIs(error.exception.dispatched, True)
                self.assertIs(error.exception.rejected, status == 403)
                self.assertIs(error.exception.retryable, retryable)
                self.assertEqual(len(transport.calls), len(prefix) + 1)

    async def test_cronjob_status_rechecks_authority_before_the_second_get(self):
        cron, _ = cronjob_pair()
        transport = KubernetesTransport([KubernetesResult(200, json.dumps(cron).encode())])
        connectors = Connectors(store=SimpleNamespace(schema_updates=False), security=None, settings=None)
        credentials = Credentials(kubernetes_credentials(kinds=("cronjob", "job")))
        execution = CanonicalConnectorExecution(SimpleNamespace(connectors=connectors))
        checks = 0

        async def authorize():
            nonlocal checks
            checks += 1
            if checks == 3:  # After confirming the first GET, before sending the second.
                raise PermissionError("Grant revoked.")

        async def observe(bound):
            return await adapter_call(bound.kubernetes, "kubernetes_cronjob_run_status", CRON_RUN)

        with (patch.object(connectors, "credentials", credentials.credentials),
              patch("app.kubernetes_operations._TRANSPORT", transport),
              self.assertRaisesRegex(PermissionError, "Grant revoked")):
            await execution.call(observe, authorize=authorize)
        self.assertEqual(transport.calls, [("GET", "/apis/batch/v1/namespaces/team-a/cronjobs/backup", None)])

    async def test_cronjob_status_refuses_unrelated_or_ambiguous_controller(self):
        for case in ("old UID", "foreign namespace", "noncontroller", "two controllers", "wrong API"):
            cron, job = cronjob_pair({"type": "Complete", "status": "True"})
            meta, owner = job["metadata"], job["metadata"]["ownerReferences"][0]
            if case == "old UID":
                owner["uid"] = JOB_UID
            elif case == "foreign namespace":
                meta["namespace"] = "team-b"
            elif case == "noncontroller":
                owner["controller"] = False
            elif case == "wrong API":
                owner["apiVersion"] = "batch/v1beta1"
            else:
                meta["ownerReferences"].append(dict(owner))
            transport = KubernetesTransport([KubernetesResult(200, json.dumps(x).encode()) for x in (cron, job)])
            with self.subTest(case=case):
                with self.assertRaises(ConnectorError) as error:
                    await self.cronjob_status(transport)
                self.assertEqual(error.exception.code, "response_unavailable")
                self.assertEqual(len(transport.calls), 2)

    async def test_cronjob_status_requires_terminal_conditions_not_counters_or_intent(self):
        cases = [
            ([{"type": "SuccessCriteriaMet", "status": "True"}], "not_terminal"),
            ([{"type": "FailureTarget", "status": "True"}], "not_terminal"),
            ([{"type": "Failed", "status": "True"}], "failed"),
            ([{"type": "Complete", "status": "True"}, {"type": "Failed", "status": "True"}], None),
            ([{"type": "Complete", "status": True}], None),
        ]
        for conditions, expected in cases:
            cron, job = cronjob_pair(*conditions)
            transport = KubernetesTransport([KubernetesResult(200, json.dumps(x).encode()) for x in (cron, job)])
            with self.subTest(conditions=conditions):
                if expected is None:
                    with self.assertRaises(ConnectorError):
                        await self.cronjob_status(transport)
                else:
                    result = await self.cronjob_status(transport)
                    self.assertEqual(result["job"]["outcome"], expected)
                    if expected == "not_terminal":
                        self.assertIsNone(result["job"]["terminal_condition"])

    async def test_pod_status_projection_keeps_identity_readiness_and_coverage(self):
        def pod(name, ready, *, namespace="team-a", terminating=False):
            return {
                "metadata": {
                    "name": name, "namespace": namespace, "resourceVersion": "12",
                    "labels": {"test.example/role": name, "other": BODY_MARKER},
                    "annotations": {"other": BODY_MARKER},
                    **({"deletionTimestamp": "2026-01-03T00:00:00Z"} if terminating else {}),
                },
                "spec": {"containers": [{"name": "server", "env": [{"name": "FIXTURE", "value": BODY_MARKER}]}]},
                "status": {
                    "phase": "Running",
                    "conditions": [{"type": "Ready", "status": ready}],
                    "containerStatuses": [{
                        "name": "server", "image": "example/server:1", "imageID": "example/server@sha256:a",
                        "ready": ready == "True", "restartCount": 1, "state": {"running": {"fixture": BODY_MARKER}},
                    }],
                },
            }

        items = [pod("api", "True"), pod("broker", "False"), pod("worker", "True", terminating=True)]
        items[1]["metadata"]["labels"]["test.example/role"] = ""

        def page(rows, continuation=""):
            return KubernetesResult(200, json.dumps({
                "kind": "PodList", "metadata": {"resourceVersion": "28", "continue": continuation}, "items": rows,
            }).encode())

        transport = KubernetesTransport([page(items), page(items[:1], "more"), page(items), page([pod("api", "True", namespace="team-b")])])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        query = {"namespace": "team-a", "kind": "pod", "label_selector": "test.example/role"}
        selected = {**query, "pod_status": {"label_key": "test.example/role"}}
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            projected = await adapter_call(adapter, "kubernetes_list", selected)
            partial = await adapter_call(adapter, "kubernetes_list", selected)
            full = await adapter_call(adapter, "kubernetes_list", query)
            with self.assertRaisesRegex(ConnectorError, "pod identity"):
                await adapter_call(adapter, "kubernetes_list", selected)

        self.assertEqual((projected["namespace"], projected["resource_version"], projected["complete"], projected["count"]),
                         ("team-a", "28", True, 3))
        self.assertEqual(projected["projection"], "pod_status")
        self.assertEqual([(p["name"], p["ready"], p["terminating"]) for p in projected["items"]],
                         [("api", True, False), ("broker", False, False), ("worker", True, True)])
        self.assertEqual(projected["items"][0], {
            "name": "api", "label": "api", "ready": True, "phase": "Running", "terminating": False,
            "containers": [{
                "name": "server", "image": "example/server:1", "image_id": "example/server@sha256:a",
                "ready": True, "restart_count": 1,
            }],
        })
        self.assertNotIn(BODY_MARKER, json.dumps(projected))
        self.assertEqual(projected["items"][1]["label"], "")
        self.assertFalse(partial["complete"])
        self.assertEqual(full["items"], items)
        self.assertNotIn("projection", full)
        self.assertEqual(transport.calls, [("GET", "/api/v1/namespaces/team-a/pods", None)] * 4)
        self.assertEqual(transport.params, [{"labelSelector": "test.example/role"}] * 4)

    async def test_pod_status_projection_refuses_other_kinds_before_dispatch(self):
        transport = KubernetesTransport()
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        with patch("app.kubernetes_operations._TRANSPORT", transport), self.assertRaises(ValidationError):
            await adapter_call(adapter, "kubernetes_list", {
                "namespace": "team-a", "kind": "deployment", "pod_status": {},
            })
        self.assertEqual(transport.calls, [])

    async def test_named_pod_status_projects_one_container_without_another_read(self):
        server = {"name": "server", "imageID": "example/server@sha256:a", "ready": True}
        sidecar = {"name": "sidecar", "imageID": "example/sidecar@sha256:b", "ready": True}
        rows = [("first", [server, sidecar]), ("last", [sidecar, server]), ("absent", [sidecar])]

        def page(entries):
            items = [{"metadata": {"name": name, "namespace": "team-a"},
                      "status": {"containerStatuses": statuses}} for name, statuses in entries]
            return KubernetesResult(200, json.dumps({
                "kind": "PodList", "metadata": {"resourceVersion": "28"}, "items": items,
            }).encode())

        transport = KubernetesTransport([page(rows), page([("duplicate", [server, server])])])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        query = {"namespace": "team-a", "kind": "pod", "pod_status": {"container": "server"}}
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "kubernetes_list", query)
            self.assertEqual(len(transport.calls), 1)
            with self.assertRaisesRegex(ConnectorError, "pod container identity"):
                await adapter_call(adapter, "kubernetes_list", query)
            with self.assertRaises(ValidationError):
                await adapter_call(adapter, "kubernetes_list", query | {"pod_status": {"container": "server*"}})
        first, last, absent = [row["containers"] for row in result["items"]]
        self.assertEqual(first, last)
        self.assertEqual([(row["name"], row["image_id"], row["ready"]) for row in first],
                         [("server", server["imageID"], True)])
        self.assertEqual(absent, [])
        self.assertEqual(transport.calls, [("GET", "/api/v1/namespaces/team-a/pods", None)] * 2)

    async def test_log_window_keeps_provider_timestamps_not_text(self):
        earliest = "2026-04-04T12:21:05.771226740+01:00"
        latest = "2026-04-04T11:21:05.771226741Z"
        body = f"{latest} {BODY_MARKER}\n{earliest} {TOKEN}\n".encode()
        older = b"2026-04-04T11:21:04.999999999Z older\n"
        mixed = older + f"{latest} {BODY_MARKER}\n".encode()
        transport = KubernetesTransport([KubernetesResult(200, rows) for rows in (body, mixed, older, b"")])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        query = {**LOG_TARGET, "since_time": LOG_SINCE}
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            window = await adapter_call(adapter, "kubernetes_logs", query)
            partial = await adapter_call(adapter, "kubernetes_logs", query)
            no_match = await adapter_call(adapter, "kubernetes_logs", query)
            empty = await adapter_call(adapter, "kubernetes_logs", query)
        self.assertEqual(transport.calls, [("GET", LOG_PATH, None)] * 4)
        self.assertEqual(transport.params, [{"tailLines": "2", "container": "server", "timestamps": "true"}] * 4)
        self.assertEqual(window, {
            "namespace": "team-a", "name": "worker-1", "container": "server", "status_code": 200,
            "log_window": {
                "since_time": LOG_SINCE, "line_limit": 2, "sampled_lines": 2,
                "matching_lines": 2, "attempt": "kubelet_selected",
                "earliest_timestamp": earliest, "latest_timestamp": latest, "complete": False,
            },
        })
        self.assertEqual(partial["log_window"], window["log_window"] | {
            "matching_lines": 1, "earliest_timestamp": latest,
        })
        self.assertEqual(no_match["log_window"], {
            "since_time": LOG_SINCE, "line_limit": 2, "sampled_lines": 1,
            "matching_lines": 0, "attempt": "kubelet_selected",
            "earliest_timestamp": None, "latest_timestamp": None, "complete": False,
        })
        self.assertEqual(empty["log_window"], no_match["log_window"] | {"sampled_lines": 0})

    async def test_log_tail_without_since_time_keeps_the_existing_contract(self):
        transport = KubernetesTransport([KubernetesResult(200, b"first\nsecond\n")])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "kubernetes_logs", LOG_TARGET)
        self.assertEqual(transport.calls, [("GET", LOG_PATH, None)])
        self.assertEqual(transport.params, [{"tailLines": "2", "container": "server"}])
        self.assertEqual(result, {
            "namespace": "team-a", "name": "worker-1", "container": "server",
            "status_code": 200, "lines": ["first", "second"],
        })

    async def test_log_window_rejects_bad_bound_or_missing_container_before_dispatch(self):
        credentials = Credentials(kubernetes_credentials())
        transport = KubernetesTransport()
        adapter = Kubernetes(credentials)
        cases = (
            {"since_time": None},
            {"since_time": "2026-04-31T11:21:05Z"},
            {"since_time": "2026-04-04T11:21:05+00:00"},
            {"since_time": LOG_SINCE, "container": None},
        )
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            for fields in cases:
                with self.subTest(fields=fields), self.assertRaises(ValidationError):
                    await adapter_call(adapter, "kubernetes_logs", LOG_TARGET | fields)
        self.assertEqual(credentials.reads, [])
        self.assertEqual(transport.calls, [])

    async def test_log_window_refuses_unstamped_and_over_limit_bodies(self):
        good = f"{LOG_SINCE} {BODY_MARKER}\n".encode()
        responses = [b"no provider timestamp", b"\n", good * 3]
        transport = KubernetesTransport([KubernetesResult(200, body) for body in responses])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            for index in range(len(responses)):
                with self.subTest(index=index):
                    with self.assertRaises(ConnectorError) as raised:
                        await adapter_call(adapter, "kubernetes_logs", {**LOG_TARGET, "since_time": LOG_SINCE})
                    self.assertEqual(raised.exception.code, "response_unavailable")
                    self.assertNotIn(BODY_MARKER, str(raised.exception))

    async def test_api_read_uses_the_granted_prefix_only(self):
        transport = APITransport([APIResult(200, {"content-type": "application/json"}, b'{"ok":true}')])
        adapter = API(Credentials(api_credentials()))
        with patch("app.api_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "api_read", {"path": "/v1/status/health"})
        self.assertEqual([(method, path) for method, path, _ in transport.calls], [("GET", "/v1/status/health")])
        self.assertEqual(result["body"], {"ok": True})

    async def test_ssh_identity_selects_the_admitted_host(self):
        transport = SSHTransport([SSHResult(0, b"host-a\n", b"")])
        adapter = SSH(Credentials(ssh_credentials("host-a.example", "host-b.example")))
        with patch("app.ssh_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "ssh_identity", {"host": "host-a.example"})
        self.assertEqual([call[0] for call in transport.calls], ["host-a.example"])
        self.assertEqual(transport.calls[0][1], ("hostname",))
        self.assertEqual((result["host"], result["hostname"], result["port"]), ("host-a.example", "host-a", 22))


class VictoriaLogsStreamTests(unittest.IsolatedAsyncioTestCase):
    args = {
        "trace_id": "a" * 32, "span_id": "b" * 16,
        "turn_id": "00000000-0000-4000-8000-000000000001",
        "broker_request_id": "00000000-0000-4000-8000-000000000002",
        "boundary_at": "2026-01-01T10:38:36.137329Z",
    }

    def records(self):
        common = {
            "service.name": "taskonaut", "taskonaut.role": "broker", "trace_id": self.args["trace_id"],
            "span_id": self.args["span_id"], "_time": "2026-01-01T10:38:36.138Z", "_msg": BODY_MARKER,
        }
        return [
            common | {k: self.args[k] for k in ("turn_id", "broker_request_id", "boundary_at")} | {
                "event": "inference.stream_boundary", "boundary": "eof", "chunks_received": "13",
                "upstream_wait_ns": "4", "chunk_processing_ns": "18", "downstream_pause_ns": "3",
            },
            common | {"event": "inference.attempt", "outcome": "completed", "upstream_status": "200"},
        ]

    async def read_stream(self, records):
        body = (records if isinstance(records, bytes)
                else b"".join((json.dumps(row) + "\n").encode() for row in records))
        transport = APITransport([APIResult(200, {"content-type": "application/x-ndjson"}, body)])
        adapter = API(Credentials(api_credentials((VICTORIALOGS_QUERY_PATH,))))
        with patch("app.api_operations._TRANSPORT", transport):
            output = await adapter_call(adapter, VICTORIALOGS_INFERENCE_STREAM, self.args)
        return output, transport.calls

    async def test_fixed_query_and_projection_match_the_exact_eof_and_control(self):
        output, calls = await self.read_stream(self.records())
        (method, path, body), = calls
        url = urlsplit(path)
        params = parse_qs(url.query)
        self.assertEqual((method, url.path, body), ("GET", VICTORIALOGS_QUERY_PATH, None))
        self.assertEqual(params["start"], ["2026-01-01T10:38:06.137329+00:00"])
        self.assertEqual(params["end"], ["2026-01-01T10:39:06.137329+00:00"])
        self.assertEqual(params["limit"], ["3"])
        self.assertIn(f'broker_request_id:="{self.args["broker_request_id"]}"', params["query"][0])
        self.assertIn(f'span_id:="{self.args["span_id"]}"', params["query"][0])
        self.assertEqual(output["state"], "matched")
        self.assertEqual(output["boundary"]["chunks_received"], 13)
        self.assertEqual(output["control"]["upstream_status"], 200)
        self.assertNotIn(BODY_MARKER, json.dumps(output))

    async def test_enrollment_probes_the_exact_prefix_without_reading_real_records(self):
        credentials = api_credentials((VICTORIALOGS_QUERY_PATH,))
        adapter = API(Credentials(credentials))
        transport = APITransport([APIResult(200, {}, b""), APIResult(200, {}, BODY_MARKER.encode())])
        with patch("app.api_operations._TRANSPORT", transport):
            await adapter.verify(credentials)
            with self.assertRaises(ConnectorError) as error:
                await adapter.verify(credentials)
        self.assertNotIn(BODY_MARKER, str(error.exception))
        for method, path, body in transport.calls:
            url = urlsplit(path)
            params = parse_qs(url.query)
            self.assertEqual((method, url.path, body), ("GET", VICTORIALOGS_QUERY_PATH, None))
            self.assertEqual(params, {"query": [f'_time:1m trace_id:="{"0" * 32}"'], "limit": ["1"]})

    async def test_mixed_prefix_envelopes_cannot_skip_the_query_probe(self):
        transport = APITransport()
        with patch("app.api_operations._TRANSPORT", transport):
            for paths in (("/health", VICTORIALOGS_QUERY_PATH), (VICTORIALOGS_QUERY_PATH, "/health")):
                credentials = api_credentials(paths)
                adapter = API(Credentials(credentials))
                with self.assertRaises(ConnectorError) as error:
                    await adapter.verify(credentials)
                self.assertIs(error.exception.dispatched, False)
        self.assertEqual(transport.calls, [])

    async def test_absence_is_incomplete_and_foreign_or_duplicate_rows_are_refused(self):
        boundary, control = self.records()
        output, _ = await self.read_stream([boundary])
        self.assertEqual(output["state"], "incomplete")
        self.assertIsNone(output["control"])
        for records in (
            [boundary, control | {"service.name": "other"}],
            [boundary, control | {"span_id": "c" * 16}],
            [boundary | {"broker_request_id": "wrong"}, control],
            [boundary | {"boundary_at": "2026-01-01T10:38:36.137330Z"}, control],
            [boundary, control | {"_time": "2026-01-01T10:39:07Z"}],
            [boundary, boundary, control],
        ):
            with self.assertRaises(ConnectorError) as error:
                await self.read_stream(records)
            self.assertEqual(error.exception.code, "response_unavailable")
            self.assertNotIn(BODY_MARKER, str(error.exception))

    async def test_duplicate_json_members_cannot_certify_the_pair(self):
        boundary, control = self.records()
        ambiguous = '{"span_id": "foreign", ' + json.dumps(boundary)[1:] + "\n" + json.dumps(control) + "\n"
        with self.assertRaises(ConnectorError) as error:
            await self.read_stream(ambiguous.encode())
        self.assertEqual(error.exception.code, "response_unavailable")

    async def test_broader_prefix_and_untyped_query_input_are_not_dispatched(self):
        adapter = API(Credentials(api_credentials(("/select",))))
        transport = APITransport()
        with patch("app.api_operations._TRANSPORT", transport):
            with self.assertRaises(ConnectorError) as error:
                await adapter_call(adapter, VICTORIALOGS_INFERENCE_STREAM, self.args)
            self.assertIs(error.exception.dispatched, False)
            with self.assertRaises(ValidationError):
                await adapter_call(adapter, VICTORIALOGS_INFERENCE_STREAM, self.args | {"query": "*"})
        self.assertEqual(transport.calls, [])


class HTTPResponseBoundsTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_refuses_size_and_encoding_before_reading_and_stops_an_unbounded_stream(self):
        original_client = httpx.AsyncClient
        bound = 16 * 1024
        connection = api_connection(api_credentials((VICTORIALOGS_QUERY_PATH,)))
        for headers, code, chunks_read in (
            ({"content-length": str(bound * 2)}, "output_limit", 0),
            ({"content-encoding": "gzip"}, "response_unavailable", 0),
            ({}, "output_limit", 2),
        ):
            consumed = []

            class ResponseStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    for chunk in (b"a" * bound, b"b", b"c"):
                        consumed.append(len(chunk))
                        yield chunk

            def response(request):
                self.assertEqual(request.headers["accept-encoding"], "identity")
                return httpx.Response(200, headers=headers, stream=ResponseStream())

            def client(**options):
                return original_client(transport=httpx.MockTransport(response), **options)

            with self.subTest(headers=headers), patch("app.api_operations.httpx.AsyncClient", new=client):
                with self.assertRaises(ConnectorError) as error:
                    await HTTPTransport().request(connection, "GET", VICTORIALOGS_QUERY_PATH, body=None,
                                                  content_type=None, timeout=1.0, max_bytes=bound)
                self.assertEqual(error.exception.code, code)
                self.assertEqual(len(consumed), chunks_read)


class ForeignTargetTests(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_targets_are_refused_before_dispatch(self):
        ssh_transport = SSHTransport()
        ssh = SSH(Credentials(ssh_credentials("host-a.example")))
        kubernetes_transport = KubernetesTransport()
        kubernetes = Kubernetes(Credentials(kubernetes_credentials()))
        api_transport = APITransport()
        api = API(Credentials(api_credentials()))
        cases = [
            (ssh, "ssh_identity", {"host": "host-b.example"}, "app.ssh_operations._TRANSPORT", ssh_transport),
            (kubernetes, "kubernetes_get",
             {"namespace": "team-b", "kind": "deployment", "name": "api"},
             "app.kubernetes_operations._TRANSPORT", kubernetes_transport),
            (kubernetes, "kubernetes_get",
             {"namespace": "team-a", "kind": "service", "name": "api"},
             "app.kubernetes_operations._TRANSPORT", kubernetes_transport),
            (api, "api_read", {"path": "/v2/status"}, "app.api_operations._TRANSPORT", api_transport),
            (api, "api_read", {"path": "/v1/status/../admin"}, "app.api_operations._TRANSPORT", api_transport),
            (api, "api_read", {"path": "https://evil.example/v1/status"},
             "app.api_operations._TRANSPORT", api_transport),
            (api, "api_read", {"path": "//evil.example/v1/status"}, "app.api_operations._TRANSPORT", api_transport),
        ]
        for adapter, name, arguments, target, transport in cases:
            with self.subTest(name=name, arguments=arguments):
                with patch(target, transport), self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, name, arguments)
                self.assertIs(caught.exception.dispatched, False)
                self.assertEqual(transport.calls, [])


class RefusedReachTests(unittest.IsolatedAsyncioTestCase):
    async def test_secret_rbac_and_delete_are_unreachable(self):
        kubernetes_transport = KubernetesTransport()
        kubernetes = Kubernetes(Credentials(kubernetes_credentials(kinds=[
            "pod", "deployment", "service", "secret", "role", "rolebinding",
        ])))
        api_transport = APITransport()
        api = API(Credentials(api_credentials()))
        with patch("app.kubernetes_operations._TRANSPORT", kubernetes_transport), \
                patch("app.api_operations._TRANSPORT", api_transport):
            for kind in ("secret", "role", "rolebinding", "configmap"):
                with self.subTest(kind=kind), self.assertRaises(ValidationError):
                    await adapter_call(kubernetes,
                        "kubernetes_get", {"namespace": "team-a", "kind": kind, "name": "api"},
                    )
            with self.assertRaises(ValidationError):
                await adapter_call(kubernetes, "kubernetes_patch", {
                    "namespace": "team-a", "kind": "service", "name": "api",
                    "resource_version": "3", "patch": {"spec": {"selector": {}}},
                })
            with self.assertRaises(ValidationError):
                await adapter_call(api, "api_write", {"method": "DELETE", "path": "/v1/status/1"})
        self.assertEqual(kubernetes_transport.calls, [])
        self.assertEqual(api_transport.calls, [])


class RedactionTests(unittest.TestCase):
    def test_redacted_input_keeps_identity_and_hashes_only(self):
        content = f"AUTH={BODY_MARKER}"
        ssh = redacted_input("ssh_file_write", {"path": "/etc/taskonaut/config.env", "content": content})
        self.assertEqual(set(ssh), {"path", "content_sha256", "content_bytes"})
        self.assertEqual(ssh["content_sha256"], hashlib.sha256(content.encode()).hexdigest())
        self.assertNotIn(BODY_MARKER, json.dumps(ssh))
        patch_body = {"spec": {"template": {"note": BODY_MARKER}}}
        kubernetes = redacted_input("kubernetes_patch", {
            "namespace": "team-a", "kind": "deployment", "name": "api",
            "resource_version": "12", "patch": patch_body,
        })
        self.assertEqual(set(kubernetes), {
            "namespace", "kind", "name", "resource_version", "patch_sha256",
        })
        self.assertEqual(kubernetes["patch_sha256"], hashlib.sha256(
            json.dumps(patch_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(),
        ).hexdigest())
        self.assertNotIn(BODY_MARKER, json.dumps(kubernetes))
        api = redacted_input("api_write", {
            "method": "POST", "path": "/v1/status", "body": {"secret": BODY_MARKER},
        })
        self.assertEqual(set(api), {"method", "path", "body_sha256", "body_bytes"})
        self.assertNotIn(BODY_MARKER, json.dumps(api))
        self.assertEqual(redacted_input("ssh_service_restart", {"unit": "taskonaut.service"}),
                         {"unit": "taskonaut.service"})


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_kubernetes_patch_retains_identity_not_the_patch(self):
        lifecycle = Lifecycle()
        transport = KubernetesTransport([
            kubernetes_object("api", "12"), kubernetes_object("api", "13"), kubernetes_object("api", "13"),
        ])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        adapter.lifecycle = lifecycle
        patch_body = {"spec": {"template": {"metadata": {"annotations": {"note": BODY_MARKER}}}}}
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "kubernetes_patch", {
                "namespace": "team-a", "kind": "deployment", "name": "api",
                "resource_version": "12", "patch": patch_body,
            })
        self.assertEqual([event[0] for event in lifecycle.events], ["prepare", "acknowledge", "observe"])
        _, before, desired = lifecycle.events[0]
        self.assertEqual(before, {"resource_version": "12"})
        self.assertNotIn("patch", desired)
        self.assertEqual(lifecycle.events[1][1]["resource_version"], "13")
        self.assertEqual(lifecycle.events[2][1:], ("confirmed", "current_state", {"resource_version": "13"}))
        self.assertNotIn(BODY_MARKER, lifecycle.dump())
        self.assertEqual(result["outcome"], "confirmed")
        self.assertEqual(result["resource_version"], "13")
        self.assertEqual([method for method, _, _ in transport.calls], ["GET", "PATCH", "GET"])
        sent = json.loads(transport.calls[1][2])
        self.assertEqual(sent["metadata"]["resourceVersion"], "12")
        self.assertEqual(sent["spec"], patch_body["spec"])

    async def test_api_write_retains_status_and_hash_not_the_body(self):
        lifecycle = Lifecycle()
        transport = APITransport([
            APIResult(200, {"content-type": "application/json"}, b'{"accepted":true}'),
            APIResult(200, {"content-type": "application/json"}, b'{"state":"done"}'),
        ])
        adapter = API(Credentials(api_credentials()))
        adapter.lifecycle = lifecycle
        with patch("app.api_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "api_write", {
                "method": "POST", "path": "/v1/status", "body": {"secret": BODY_MARKER},
            })
        self.assertEqual([event[0] for event in lifecycle.events], ["prepare", "acknowledge", "observe"])
        desired, acknowledgement = lifecycle.events[0][2], lifecycle.events[1][1]
        self.assertNotIn(BODY_MARKER, json.dumps([desired, acknowledgement]))
        self.assertEqual(desired["body_sha256"], hashlib.sha256(
            json.dumps({"secret": BODY_MARKER}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(),
        ).hexdigest())
        self.assertEqual(acknowledgement["sha256"], hashlib.sha256(b'{"accepted":true}').hexdigest())
        observed = lifecycle.events[2]
        self.assertEqual(observed[1:3], ("confirmed", "current_state"))
        self.assertEqual(observed[3]["sha256"], hashlib.sha256(b'{"state":"done"}').hexdigest())
        self.assertEqual(result["outcome"], "confirmed")

    async def test_ssh_write_retains_hashes_not_the_content(self):
        lifecycle = Lifecycle()
        content = f"AUTH={BODY_MARKER}"
        before_sha = hashlib.sha256(b"previous").hexdigest()
        desired_sha = hashlib.sha256(content.encode()).hexdigest()
        transport = SSHTransport([
            SSHResult(0, f"{before_sha}  /etc/taskonaut/config.env\n".encode(), b""),
            SSHResult(0, b"/etc/taskonaut/.taskonaut-ab12cd\n", b""),
            SSHResult(0, b"", b""),
            SSHResult(0, f"{desired_sha}  /etc/taskonaut/.taskonaut-ab12cd\n".encode(), b""),
            SSHResult(0, b"", b""),
            SSHResult(0, b"", b""),
            SSHResult(0, b"", b""),
            SSHResult(0, f"{desired_sha}  /etc/taskonaut/config.env\n".encode(), b""),
        ])
        adapter = SSH(Credentials(ssh_credentials("host-a.example")))
        adapter.lifecycle = lifecycle
        with patch("app.ssh_operations._TRANSPORT", transport):
            result = await adapter_call(adapter, "ssh_file_write", {
                "host": "host-a.example", "path": "/etc/taskonaut/config.env",
                "content": content, "expected_sha256": before_sha,
            })
        self.assertEqual([event[0] for event in lifecycle.events], ["prepare", "acknowledge", "observe"])
        self.assertEqual(lifecycle.events[0][1], {"sha256": before_sha})
        self.assertEqual(lifecycle.events[0][2], {"path": "/etc/taskonaut/config.env", "sha256": desired_sha})
        self.assertEqual(lifecycle.events[1][1]["sha256"], desired_sha)
        self.assertEqual(lifecycle.events[2][3], {"sha256": desired_sha})
        self.assertNotIn(BODY_MARKER, lifecycle.dump())
        self.assertEqual(result["sha256"], desired_sha)
        self.assertEqual(result["outcome"], "confirmed")
        self.assertEqual([argv[0] for _, argv, _ in transport.calls], [
            "sha256sum", "mktemp", "tee", "sha256sum", "chmod", "chgrp", "mv", "sha256sum",
        ])
        self.assertEqual(transport.calls[1][1][2], "/etc/taskonaut/.taskonaut-XXXXXX")
        self.assertEqual(transport.calls[2][1][2], "/etc/taskonaut/.taskonaut-ab12cd")
        self.assertEqual(transport.calls[4][1][1], "--reference=/etc/taskonaut/config.env")
        self.assertEqual(transport.calls[5][1][1], "--reference=/etc/taskonaut/config.env")
        self.assertEqual(transport.calls[6][1][-1], "/etc/taskonaut/config.env")

    async def test_ssh_partial_upload_never_replaces_the_file(self):
        lifecycle = Lifecycle()
        before_sha = hashlib.sha256(b"previous").hexdigest()
        transport = SSHTransport([
            SSHResult(0, f"{before_sha}  /etc/taskonaut/config.env\n".encode(), b""),
            SSHResult(0, b"/etc/taskonaut/.taskonaut-ff00aa\n", b""),
            SSHResult(0, b"", b""),
            SSHResult(0, f"{hashlib.sha256(b'trunc').hexdigest()}  /etc/taskonaut/.taskonaut-ff00aa\n".encode(), b""),
        ])
        adapter = SSH(Credentials(ssh_credentials("host-a.example")))
        adapter.lifecycle = lifecycle
        with patch("app.ssh_operations._TRANSPORT", transport):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "ssh_file_write", {
                    "host": "host-a.example", "path": "/etc/taskonaut/config.env",
                    "content": "AUTH=next", "expected_sha256": before_sha,
                })
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertNotIn("mv", [argv[0] for _, argv, _ in transport.calls])
        self.assertEqual(lifecycle.events[-1][1:3], ("unknown", "insufficient_evidence"))

    async def test_ssh_unreadable_precondition_is_not_dispatched(self):
        lifecycle = Lifecycle()
        transport = SSHTransport([SSHResult(1, b"", b"No such file or directory")])
        adapter = SSH(Credentials(ssh_credentials("host-a.example")))
        adapter.lifecycle = lifecycle
        with patch("app.ssh_operations._TRANSPORT", transport):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "ssh_file_write", {
                    "host": "host-a.example", "path": "/etc/taskonaut/config.env",
                    "content": "AUTH=next", "expected_sha256": "0" * 64,
                })
        self.assertFalse(caught.exception.dispatched)
        self.assertEqual([argv[0] for _, argv, _ in transport.calls], ["sha256sum"])
        self.assertEqual(lifecycle.events, [])

    def test_every_write_operation_has_a_reconciliation_read_or_manual_hold(self):
        self.assertEqual(
            set(OPERATIONS),
            set(RECONCILIATION_READS) | MANUAL_RECONCILIATION_OPERATIONS,
        )
        self.assertFalse(set(RECONCILIATION_READS) & MANUAL_RECONCILIATION_OPERATIONS)


class OutcomeUnknownTests(unittest.IsolatedAsyncioTestCase):
    async def test_kubernetes_lost_patch_is_unknown(self):
        lifecycle = Lifecycle()
        transport = KubernetesTransport([
            kubernetes_object("api", "12"),
            ConnectorError("lost", code="outcome_unknown", dispatched=True),
        ])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        adapter.lifecycle = lifecycle
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "kubernetes_patch", {
                    "namespace": "team-a", "kind": "deployment", "name": "api",
                    "resource_version": "12", "patch": {"spec": {"replicas": 0}},
                })
        self.assertEqual((caught.exception.code, caught.exception.dispatched), ("outcome_unknown", True))
        self.assertEqual(lifecycle.events[-1][1:3], ("unknown", "insufficient_evidence"))
        self.assertEqual([method for method, _, _ in transport.calls], ["GET", "PATCH"])

    async def test_kubernetes_readback_regression_is_unknown(self):
        lifecycle = Lifecycle()
        transport = KubernetesTransport([
            kubernetes_object("api", "12"), kubernetes_object("api", "13"), kubernetes_object("api", "12"),
        ])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        adapter.lifecycle = lifecycle
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "kubernetes_patch", {
                    "namespace": "team-a", "kind": "deployment", "name": "api",
                    "resource_version": "12", "patch": {"spec": {"replicas": 1}},
                })
        self.assertEqual((caught.exception.code, caught.exception.dispatched), ("outcome_unknown", True))
        self.assertEqual(lifecycle.events[-1][1:3], ("unknown", "insufficient_evidence"))
        self.assertEqual(lifecycle.events[-1][3], {"resource_version": "12"})

    async def test_stale_resource_version_is_refused_before_patch(self):
        lifecycle = Lifecycle()
        transport = KubernetesTransport([kubernetes_object("api", "12")])
        adapter = Kubernetes(Credentials(kubernetes_credentials()))
        adapter.lifecycle = lifecycle
        with patch("app.kubernetes_operations._TRANSPORT", transport):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "kubernetes_patch", {
                    "namespace": "team-a", "kind": "deployment", "name": "api",
                    "resource_version": "11", "patch": {"spec": {"replicas": 1}},
                })
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual([method for method, _, _ in transport.calls], ["GET"])
        self.assertEqual(lifecycle.events, [])

    async def test_ssh_and_api_lost_writes_are_unknown(self):
        ssh_lifecycle = Lifecycle()
        ssh_transport = SSHTransport([
            SSHResult(0, f"{hashlib.sha256(b'previous').hexdigest()}  /etc/taskonaut/config.env\n".encode(), b""),
            ConnectorError("lost", code="outcome_unknown", dispatched=True),
        ])
        ssh = SSH(Credentials(ssh_credentials("host-a.example")))
        ssh.lifecycle = ssh_lifecycle
        api_lifecycle = Lifecycle()
        api_transport = APITransport([ConnectorError("lost", code="outcome_unknown", dispatched=True)])
        api = API(Credentials(api_credentials()))
        api.lifecycle = api_lifecycle
        with patch("app.ssh_operations._TRANSPORT", ssh_transport):
            with self.assertRaises(ConnectorError) as ssh_error:
                await adapter_call(ssh, "ssh_file_write", {
                    "host": "host-a.example", "path": "/etc/taskonaut/config.env",
                    "content": "x", "expected_sha256": hashlib.sha256(b"previous").hexdigest(),
                })
        with patch("app.api_operations._TRANSPORT", api_transport):
            with self.assertRaises(ConnectorError) as api_error:
                await adapter_call(api, "api_write", {"method": "POST", "path": "/v1/status", "body": {"a": 1}})
        for error, lifecycle in ((ssh_error.exception, ssh_lifecycle), (api_error.exception, api_lifecycle)):
            self.assertEqual((error.code, error.dispatched), ("outcome_unknown", True))
            self.assertEqual(lifecycle.events[-1][1:3], ("unknown", "insufficient_evidence"))


class CredentialLeakTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_credentials_never_reach_results(self):
        headers = {
            "content-type": "application/json", "set-cookie": "session=fixture",
            "authorization": f"Bearer {TOKEN}",
        }
        api_transport = APITransport([APIResult(200, headers, b'{"ok":true}')])
        api = API(Credentials(api_credentials()))
        ssh_transport = SSHTransport([SSHResult(0, b"host-a\n", b"")])
        ssh = SSH(Credentials(ssh_credentials("host-a.example")))
        kubernetes_transport = KubernetesTransport([KubernetesResult(403, json.dumps({
            "message": f"token {TOKEN} is not authorized",
        }).encode())])
        kubernetes = Kubernetes(Credentials(kubernetes_credentials()))
        with patch("app.api_operations._TRANSPORT", api_transport):
            api_result = await adapter_call(api, "api_read", {"path": "/v1/status"})
        with patch("app.ssh_operations._TRANSPORT", ssh_transport):
            ssh_result = await adapter_call(ssh, "ssh_identity", {"host": "host-a.example"})
        with patch("app.kubernetes_operations._TRANSPORT", kubernetes_transport):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(kubernetes,
                    "kubernetes_get", {"namespace": "team-a", "kind": "deployment", "name": "api"},
                )
        self.assertEqual(set(api_result["headers"]), {"content-type"})
        for value in (api_result, ssh_result):
            self.assertNotIn(TOKEN, json.dumps(value))
        self.assertNotIn("fixture-private-key-material", json.dumps(ssh_result))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))


class ReconcileTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconciliation_observes_the_admitted_target(self):
        kubernetes_transport = KubernetesTransport([kubernetes_object("api", "13")])
        kubernetes = Kubernetes(Credentials(kubernetes_credentials()))
        api_transport = APITransport([APIResult(200, {"content-type": "application/json"}, b'{"state":"done"}')])
        api = API(Credentials(api_credentials()))
        ssh_transport = SSHTransport([
            SSHResult(0, f"{hashlib.sha256(b'next').hexdigest()}  /etc/taskonaut/config.env\n".encode(), b""),
            SSHResult(0, b"active\n", b""),
        ])
        ssh = SSH(Credentials(ssh_credentials("host-a.example")))
        with patch("app.kubernetes_operations._TRANSPORT", kubernetes_transport):
            kubernetes_outcome = await kubernetes.reconcile(
                {"desired": {"namespace": "team-a", "kind": "deployment", "name": "api",
                             "resource_version": "12", "patch_sha256": "0" * 64}},
                {"resource_version": "13"}, credentials=kubernetes_credentials(),
            )
        with patch("app.api_operations._TRANSPORT", api_transport):
            api_outcome = await api.reconcile(
                {"desired": {"method": "POST", "path": "/v1/status", "body_sha256": "0" * 64}},
                {"status_code": 200, "sha256": "0" * 64}, credentials=api_credentials(),
            )
        with patch("app.ssh_operations._TRANSPORT", ssh_transport):
            file_outcome = await ssh.reconcile(
                {"desired": {"path": "/etc/taskonaut/config.env", "sha256": hashlib.sha256(b"next").hexdigest()}},
                None, credentials=ssh_credentials("host-a.example"),
            )
            restart_outcome = await ssh.reconcile(
                {"desired": {"unit": "taskonaut.service", "action": "restart"}},
                {"unit": "taskonaut.service", "active": "active"}, credentials=ssh_credentials("host-a.example"),
            )
        self.assertEqual(kubernetes_outcome[:2], ("confirmed", "acknowledged_identity"))
        self.assertEqual(kubernetes_outcome[2]["resource_version"], "13")
        self.assertEqual(api_outcome[:2], ("confirmed", "acknowledged_identity"))
        self.assertEqual(api_outcome[2]["path"], "/v1/status")
        self.assertEqual(file_outcome[:2], ("confirmed", "current_state"))
        self.assertEqual(restart_outcome[:2], ("confirmed", "acknowledged_identity"))
        self.assertEqual([method for method, _, _ in kubernetes_transport.calls], ["GET"])
        self.assertEqual([method for method, _, _ in api_transport.calls], ["GET"])
        self.assertTrue(all("systemctl" not in call[1][0] for call in ssh_transport.calls[:1]))

    async def test_reconciliation_without_evidence_is_unknown(self):
        kubernetes_transport = KubernetesTransport([
            kubernetes_object("api", "12"),
            ConnectorError("unreachable", code="connection_unavailable", dispatched=False),
        ])
        kubernetes = Kubernetes(Credentials(kubernetes_credentials()))
        api_transport = APITransport([APIResult(500, {}, b"{}")])
        api = API(Credentials(api_credentials()))
        ssh_transport = SSHTransport([
            ConnectorError("unreachable", code="connection_unavailable", dispatched=False),
            SSHResult(0, b"inactive\n", b""),
        ])
        ssh = SSH(Credentials(ssh_credentials("host-a.example")))
        with patch("app.kubernetes_operations._TRANSPORT", kubernetes_transport):
            divergent = await kubernetes.reconcile(
                {"desired": {"namespace": "team-a", "kind": "deployment", "name": "api"}},
                {"resource_version": "13"}, credentials=kubernetes_credentials(),
            )
            unreachable = await kubernetes.reconcile(
                {"desired": {"namespace": "team-a", "kind": "deployment", "name": "api"}},
                {"resource_version": "13"}, credentials=kubernetes_credentials(),
            )
        with patch("app.api_operations._TRANSPORT", api_transport):
            failed = await api.reconcile(
                {"desired": {"path": "/v1/status"}}, {"status_code": 200}, credentials=api_credentials(),
            )
        with patch("app.ssh_operations._TRANSPORT", ssh_transport):
            unreadable = await ssh.reconcile(
                {"desired": {"path": "/etc/taskonaut/config.env", "sha256": "0" * 64}},
                None, credentials=ssh_credentials("host-a.example"),
            )
            changed = await ssh.reconcile(
                {"desired": {"unit": "taskonaut.service", "action": "restart"}},
                {"unit": "taskonaut.service", "active": "active"}, credentials=ssh_credentials("host-a.example"),
            )
        for outcome in (divergent, unreachable, failed, unreadable, changed):
            self.assertEqual(outcome, ("unknown", "insufficient_evidence", None))

    async def test_reconciliation_refuses_a_foreign_target(self):
        kubernetes_transport = KubernetesTransport()
        kubernetes = Kubernetes(Credentials(kubernetes_credentials()))
        api_transport = APITransport()
        api = API(Credentials(api_credentials()))
        with patch("app.kubernetes_operations._TRANSPORT", kubernetes_transport), \
                patch("app.api_operations._TRANSPORT", api_transport):
            kubernetes_outcome = await kubernetes.reconcile(
                {"desired": {"namespace": "team-b", "kind": "deployment", "name": "api"}},
                {"resource_version": "13"}, credentials=kubernetes_credentials(),
            )
            api_outcome = await api.reconcile(
                {"desired": {"path": "/v2/status"}}, {"status_code": 200}, credentials=api_credentials(),
            )
        self.assertEqual(kubernetes_outcome[0], "unknown")
        self.assertEqual(api_outcome[0], "unknown")
        self.assertEqual(kubernetes_transport.calls, [])
        self.assertEqual(api_transport.calls, [])


class WiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_victorialogs_read_resolves_on_the_selected_read_only_grant(self):
        from taskonaut.connections import admitted_catalog_operation, resolve_scoped_name, scoped_operation_name
        from taskonaut.contracts import Grant

        grant = Grant(id=INSTANCE, kind="api", revision=1, credential="", read_only=True,
                      policy={"product": {"provider": "api"}})
        scope = SimpleNamespace(grants=(grant,), goal_contract=None)
        wire = scoped_operation_name(grant.kind, grant.id, VICTORIALOGS_INFERENCE_STREAM)
        selected, operation = resolve_scoped_name(scope, wire)
        self.assertEqual(operation, VICTORIALOGS_INFERENCE_STREAM)
        descriptor = admitted_catalog_operation(selected, operation, reads_only=True)
        self.assertEqual((descriptor.effect, descriptor.remote_inference), ("read", False))
        self.assertIsNone(admitted_catalog_operation(selected, "api_write"))

    async def test_infrastructure_writes_are_reconciliation_operations(self):
        from taskonaut.connector_effects import OPERATIONS, RECONCILIATION_READS
        from taskonaut.goal_contracts import CONNECTOR_WRITE_EFFECTS, INFRASTRUCTURE_WRITE_ALLOWANCES

        for name in ("ssh_file_write", "ssh_service_restart", "kubernetes_patch", "api_write"):
            self.assertIn(name, OPERATIONS)
            self.assertIn(name, RECONCILIATION_READS)
            self.assertIn(name, INFRASTRUCTURE_WRITE_ALLOWANCES)
        self.assertEqual(CONNECTOR_WRITE_EFFECTS["kubernetes_patch"], "deploy")
        self.assertEqual(CONNECTOR_WRITE_EFFECTS["api_write"], "write")
        self.assertEqual(CONNECTOR_WRITE_EFFECTS["kubernetes_get"], "read")

    async def test_infrastructure_writes_require_their_goal_allowances(self):
        from taskonaut.contracts import Grant
        from taskonaut.goal_contracts import EngineeringGoalTerms
        from taskonaut.goals import Goals

        grant = Grant(id="grant-1", kind="kubernetes", revision=1, credential="", read_only=False,
                      policy={"product": {"provider": "kubernetes"}})

        def scope(effects):
            terms = EngineeringGoalTerms(
                version=1, allowed_targets=("grant:grant-1",), allowed_effects=tuple(effects),
                deadline=None, acceptance_phase="source", acceptance_policy=None, runtime_requirement=None,
            )
            contract = SimpleNamespace(terms=terms)
            return SimpleNamespace(goal_contract=contract)

        Goals.authorize_tool(scope(["read", "deploy"]), "kubernetes_patch",
                             {"namespace": "team-a", "kind": "deployment", "name": "api"}, [grant])
        Goals.authorize_tool(scope(["read"]), "kubernetes_get",
                             {"namespace": "team-a", "kind": "deployment", "name": "api"}, [grant])
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope(["read"]), "kubernetes_patch",
                                 {"namespace": "team-a", "kind": "deployment", "name": "api"}, [grant])
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope(["write", "publish", "deploy"]), "api_write",
                                 {"method": "POST", "path": "/v1/status"}, [
                                     Grant(id="grant-2", kind="api", revision=1, credential="", read_only=False,
                                           policy={"product": {"provider": "api"}}),
                                 ])
