"""Strict server-owned connection envelopes for infrastructure operations.

Credentials are validated once when an operator connects a target and again on
every dispatch. Grants carry only a reference to one exact host, namespace or
API path prefix; the narrowed envelope never leaves the trusted worker.
"""

from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .connector_errors import ConnectorError

MAX_SSH_HOSTS = 20
MAX_KUBERNETES_NAMESPACES = 20
MAX_API_PATHS = 20
MAX_PRIVATE_KEY_BYTES = 32_768
MAX_KNOWN_HOSTS_BYTES = 32_768
MAX_CA_BYTES = 65_536
MAX_WRITE_PATHS = 50
MAX_UNITS = 50
# Each grant is narrowed to exactly one target of this kind.
REFERENCE_KEYS = {"ssh": "ssh_host", "kubernetes": "kubernetes_namespace", "api": "api_path"}
VICTORIALOGS_QUERY_PATH = "/select/logsql/query"

HOST = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
USERNAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:-]{0,127}$")
NAMESPACE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
KUBERNETES_NAME = re.compile(r"^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?$")
CONTAINER = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
PEM = re.compile(r"^-----BEGIN [A-Z0-9 ]+-----[\s\S]+-----END [A-Z0-9 ]+-----\s*$")
HOST_KEY = re.compile(r"^[A-Za-z0-9*?\[\],.:|@+/=-]+$")


def _invalid(provider: str) -> ConnectorError:
    return ConnectorError(
        f"Configure an explicit {provider} connection envelope; the supplied value is not usable.",
        dispatched=False,
    )


def _text(value: object, *, provider: str, maximum: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise _invalid(provider)
    if (not value and not allow_empty) or len(value.encode("utf-8")) > maximum:
        raise _invalid(provider)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise _invalid(provider)
    return value


def _multiline_text(value: object, *, provider: str, maximum: int) -> str:
    """PEM keys and known-hosts files are multi-line by definition."""
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > maximum:
        raise _invalid(provider)
    if any((ord(char) < 32 and char not in "\t\n\r") or ord(char) == 127 for char in value):
        raise _invalid(provider)
    return value


def _https_endpoint(value: object, *, provider: str) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise _invalid(provider)
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise _invalid(provider) from None
    if (
        url.scheme != "https" or not url.hostname or url.username is not None
        or url.password is not None or url.query or url.fragment
        or port == 0 or url.path not in {"", "/"}
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
    ):
        raise _invalid(provider)
    return f"https://{url.netloc.lower()}"


def _absolute_path(value: object, *, provider: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        raise _invalid(provider)
    if (
        "?" in value or "#" in value or "\\" in value or "%" in value
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
    ):
        raise _invalid(provider)
    normalized = posixpath.normpath(value)
    if normalized != value or normalized == "/" or ".." in normalized.split("/"):
        raise _invalid(provider)
    if len(value.encode("utf-8")) > maximum:
        raise _invalid(provider)
    return normalized


def _unique_strings(value: object, pattern: re.Pattern[str], *, provider: str, maximum: int,
                    allow_empty: bool = False) -> tuple[str, ...]:
    """One exact, de-duplicated scope list; only an explicitly optional scope may be empty."""
    if not isinstance(value, list) or len(value) > maximum or (not value and not allow_empty):
        raise _invalid(provider)
    selected: list[str] = []
    for item in value:
        if not isinstance(item, str) or pattern.fullmatch(item) is None:
            raise _invalid(provider)
        if item in selected:
            raise _invalid(provider)
        selected.append(item)
    return tuple(selected)


@dataclass(frozen=True)
class SSHTarget:
    host: str
    port: int
    username: str
    private_key: str = field(repr=False)
    known_hosts: str = field(repr=False)
    read_units: tuple[str, ...] = ()
    write_units: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "private_key": self.private_key,
            "known_hosts": self.known_hosts,
            "read_units": list(self.read_units),
            "write_units": list(self.write_units),
            "write_paths": list(self.write_paths),
        }


@dataclass(frozen=True)
class SSHConnection:
    targets: tuple[SSHTarget, ...]

    @property
    def reference_key(self) -> str:
        return REFERENCE_KEYS["ssh"]

    @property
    def references(self) -> tuple[str, ...]:
        return tuple(target.host for target in self.targets)

    def narrowed(self, host: str) -> SSHConnection:
        selected = tuple(target for target in self.targets if target.host == host)
        if len(selected) != 1:
            raise ConnectorError("The selected SSH target is unavailable.", dispatched=False)
        return SSHConnection(selected)

    def as_credentials(self) -> dict[str, object]:
        if len(self.targets) != 1:
            return {"kind": "personal", "hosts": [target.as_dict() for target in self.targets]}
        target = self.targets[0]
        # The top-level copy is used only by credential redaction; dispatch reads
        # the canonical ``hosts`` list.
        return {
            "kind": "personal",
            "hosts": [target.as_dict()],
            "host": target.host,
            "private_key": target.private_key,
            "known_hosts": target.known_hosts,
        }


@dataclass(frozen=True)
class KubernetesConnection:
    api_server: str
    token: str = field(repr=False)
    ca_pem: str = field(repr=False)
    namespaces: tuple[str, ...]
    kinds: tuple[str, ...]

    @property
    def reference_key(self) -> str:
        return REFERENCE_KEYS["kubernetes"]

    @property
    def references(self) -> tuple[str, ...]:
        return self.namespaces

    def narrowed(self, namespace: str) -> KubernetesConnection:
        if namespace not in self.namespaces:
            raise ConnectorError("The selected Kubernetes namespace is unavailable.", dispatched=False)
        return KubernetesConnection(self.api_server, self.token, self.ca_pem, (namespace,), self.kinds)

    def as_credentials(self) -> dict[str, object]:
        return {
            "kind": "personal",
            "api_server": self.api_server,
            "token": self.token,
            "ca_pem": self.ca_pem,
            "namespaces": list(self.namespaces),
            "kinds": list(self.kinds),
        }


@dataclass(frozen=True)
class APIConnection:
    base_url: str
    token: str = field(repr=False)
    paths: tuple[str, ...]

    @property
    def reference_key(self) -> str:
        return REFERENCE_KEYS["api"]

    @property
    def references(self) -> tuple[str, ...]:
        return self.paths

    def narrowed(self, path: str) -> APIConnection:
        selected = next((prefix for prefix in self.paths if prefix == path), None)
        if selected is None:
            raise ConnectorError("The selected API path prefix is unavailable.", dispatched=False)
        return APIConnection(self.base_url, self.token, (selected,))

    def allows(self, path: str) -> bool:
        return any(path == prefix or path.startswith(prefix + "/") for prefix in self.paths)

    def as_credentials(self) -> dict[str, object]:
        return {
            "kind": "personal",
            "base_url": self.base_url,
            "token": self.token,
            "paths": list(self.paths),
        }


INFRASTRUCTURE_CONNECTION = SSHConnection | KubernetesConnection | APIConnection


def target_fingerprint(connection: INFRASTRUCTURE_CONNECTION, reference: str) -> str:
    """Bind one grant to the exact admitted target, never to credential material.

    A reconnect that keeps the reference but changes the host account or the
    API origin produces another fingerprint, so the saved grant stops matching.
    """
    if isinstance(connection, SSHConnection):
        target = next((item for item in connection.targets if item.host == reference), None)
        if target is None:
            raise ConnectorError("The selected SSH target is unavailable.", dispatched=False)
        identity: dict[str, object] = {
            "host": target.host, "port": target.port, "username": target.username,
            "known_hosts_sha256": hashlib.sha256(target.known_hosts.encode()).hexdigest(),
        }
    elif isinstance(connection, KubernetesConnection):
        connection.narrowed(reference)
        identity = {"api_server": connection.api_server}
    else:
        connection.narrowed(reference)
        identity = {"base_url": connection.base_url}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _ssh_target(value: object) -> SSHTarget:
    provider = "SSH"
    if not isinstance(value, dict):
        raise _invalid(provider)
    host = value.get("host")
    if not isinstance(host, str) or HOST.fullmatch(host) is None:
        raise _invalid(provider)
    port = value.get("port", 22)
    if type(port) is not int or not 1 <= port <= 65_535:
        raise _invalid(provider)
    username = value.get("username")
    if not isinstance(username, str) or USERNAME.fullmatch(username) is None:
        raise _invalid(provider)
    private_key = _multiline_text(value.get("private_key"), provider=provider, maximum=MAX_PRIVATE_KEY_BYTES)
    if not PEM.fullmatch(private_key):
        raise _invalid(provider)
    known_hosts = _multiline_text(value.get("known_hosts"), provider=provider, maximum=MAX_KNOWN_HOSTS_BYTES)
    for line in (item for item in known_hosts.splitlines()
                 if item.strip() and not item.lstrip().startswith("#")):
        fields = line.split()
        if fields and fields[0] in {"@cert-authority", "@revoked"}:
            fields = fields[1:]
        if len(fields) < 3 or HOST_KEY.fullmatch(fields[0]) is None or not fields[2]:
            raise _invalid(provider)
        comment = " ".join(fields[3:])
        if any(ord(char) < 32 or ord(char) == 127 for char in comment):
            raise _invalid(provider)
        try:
            base64.b64decode(fields[2], validate=True)
        except ValueError:
            raise _invalid(provider) from None
    read_units = _unique_strings(
        value.get("read_units", []), UNIT, provider=provider, maximum=MAX_UNITS, allow_empty=True,
    )
    # An SSH target without readable units is identity only. Writable units stay
    # impossible without a readable unit, and file paths keep their own explicit
    # list, so an empty scope never widens into "every unit".
    write_units = _unique_strings(
        value.get("write_units", []), UNIT, provider=provider, maximum=MAX_UNITS,
    ) if value.get("write_units") else ()
    if not set(write_units) <= set(read_units):
        raise ConnectorError("Writable SSH units must also be readable.", dispatched=False)
    raw_paths = value.get("write_paths", [])
    if not isinstance(raw_paths, list) or len(raw_paths) > MAX_WRITE_PATHS:
        raise _invalid(provider)
    write_paths = tuple(
        _absolute_path(item, provider=provider, maximum=1024) for item in raw_paths
    )
    if len(set(write_paths)) != len(write_paths):
        raise _invalid(provider)
    return SSHTarget(host, port, username, private_key, known_hosts, read_units, write_units, write_paths)


def ssh_connection(credentials: object) -> SSHConnection:
    provider = "SSH"
    if not isinstance(credentials, dict):
        raise _invalid(provider)
    hosts = credentials.get("hosts")
    if not isinstance(hosts, list) or not 1 <= len(hosts) <= MAX_SSH_HOSTS:
        raise _invalid(provider)
    targets = tuple(_ssh_target(item) for item in hosts)
    if len({target.host for target in targets}) != len(targets):
        raise ConnectorError("Select each SSH target only once.", dispatched=False)
    return SSHConnection(targets)


KUBERNETES_KINDS = (
    "pod", "deployment", "statefulset", "daemonset", "job", "cronjob", "service", "ingress",
)
KUBERNETES_WRITE_KINDS = ("deployment", "statefulset", "daemonset")


def kubernetes_connection(credentials: object) -> KubernetesConnection:
    provider = "Kubernetes"
    if not isinstance(credentials, dict):
        raise _invalid(provider)
    api_server = _https_endpoint(credentials.get("api_server"), provider=provider)
    token = _text(credentials.get("token"), provider=provider, maximum=8192)
    ca_pem = credentials.get("ca_pem", "")
    if not isinstance(ca_pem, str) or len(ca_pem.encode("utf-8")) > MAX_CA_BYTES:
        raise _invalid(provider)
    if ca_pem and not PEM.fullmatch(ca_pem):
        raise _invalid(provider)
    namespaces = _unique_strings(
        credentials.get("namespaces"), NAMESPACE, provider=provider, maximum=MAX_KUBERNETES_NAMESPACES,
    )
    kinds = credentials.get("kinds", list(KUBERNETES_KINDS))
    if not isinstance(kinds, list) or not 1 <= len(kinds) <= len(KUBERNETES_KINDS):
        raise _invalid(provider)
    if any(not isinstance(kind, str) or kind not in KUBERNETES_KINDS for kind in kinds):
        raise _invalid(provider)
    if len(set(kinds)) != len(kinds):
        raise _invalid(provider)
    return KubernetesConnection(api_server, token, ca_pem, namespaces, tuple(kinds))


def api_connection(credentials: object) -> APIConnection:
    provider = "API"
    if not isinstance(credentials, dict):
        raise _invalid(provider)
    base_url = _https_endpoint(credentials.get("base_url"), provider=provider)
    token = _text(credentials.get("token"), provider=provider, maximum=8192)
    raw_paths = credentials.get("paths")
    if not isinstance(raw_paths, list) or not 1 <= len(raw_paths) <= MAX_API_PATHS:
        raise _invalid(provider)
    paths = tuple(_absolute_path(item, provider=provider, maximum=1024) for item in raw_paths)
    if len(set(paths)) != len(paths):
        raise ConnectorError("Select each API path prefix only once.", dispatched=False)
    if VICTORIALOGS_QUERY_PATH in paths and len(paths) != 1:
        raise ConnectorError("VictoriaLogs requires a dedicated API connection.", dispatched=False)
    return APIConnection(base_url, token, paths)


CONNECTIONS = {
    "ssh": ssh_connection,
    "kubernetes": kubernetes_connection,
    "api": api_connection,
}

INFRASTRUCTURE_WRITE_OPERATIONS = frozenset({
    "ssh_file_write", "ssh_service_restart", "kubernetes_patch", "api_write",
})


def redacted_input(operation: str, payload: object) -> dict[str, object]:
    """Keep dispatch identity and hashes for retained evidence, never input bodies."""
    value = payload if isinstance(payload, dict) else {}
    if operation == "ssh_file_write":
        content = value.get("content")
        raw = content.encode("utf-8") if isinstance(content, str) else b""
        return {
            "path": value.get("path"),
            "content_sha256": hashlib.sha256(raw).hexdigest(),
            "content_bytes": len(raw),
        }
    if operation == "ssh_service_restart":
        return {"unit": value.get("unit")}
    if operation == "kubernetes_patch":
        patch = value.get("patch")
        encoded = json.dumps(patch, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        return {
            "namespace": value.get("namespace"),
            "kind": value.get("kind"),
            "name": value.get("name"),
            "resource_version": value.get("resource_version"),
            "patch_sha256": hashlib.sha256(encoded).hexdigest(),
        }
    if operation == "api_write":
        body = value.get("body")
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        return {
            "method": value.get("method"),
            "path": value.get("path"),
            "body_sha256": hashlib.sha256(encoded).hexdigest(),
            "body_bytes": len(encoded),
        }
    return {}


def is_kubernetes_name(value: str) -> bool:
    return KUBERNETES_NAME.fullmatch(value) is not None


def is_kubernetes_container(value: str) -> bool:
    return CONTAINER.fullmatch(value) is not None
