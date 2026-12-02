"""Admitted SSH, Kubernetes and API targets: exact scope, redaction, evidence."""

import base64
import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.api_operations import API, APIResult
from app.connector_errors import ConnectorError
from app.infrastructure_connections import redacted_input
from app.kubernetes_operations import Kubernetes, KubernetesResult
from app.ssh_operations import SSH, SSHResult
from pydantic import ValidationError

from taskonaut.connector_effects import MANUAL_RECONCILIATION_OPERATIONS, OPERATIONS, RECONCILIATION_READS

TOKEN = "fixture-token-value"
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "fixture-private-key-material\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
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
        self.results = list(results)

    async def request(self, connection, method, path, *, params, body, content_type, timeout, max_bytes):
        self.calls.append((method, path, body))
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
