"""Comparable routing fields of a named, selector-backed Kubernetes Service."""

from __future__ import annotations

import re
from typing import Any

import yaml

from .connector_errors import ConnectorError
from .infrastructure_connections import is_kubernetes_container

MAX_SERVICE_MANIFEST_BYTES = 64 * 1024
PORT_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,13}[a-z0-9])?")
DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,18})")


def _unavailable() -> ConnectorError:
    return ConnectorError("The source did not confirm one supported Service routing record.",
                          code="response_unavailable", dispatched=True)


def _port_number(value: object) -> bool:
    return type(value) is int and 1 <= value <= 65535


def _target_port(value: object) -> bool:
    return _port_number(value) or (
        isinstance(value, str) and PORT_NAME.fullmatch(value) is not None
        and "--" not in value and any("a" <= ch <= "z" for ch in value)
    )


def service_routing(value: object, name: str, *, namespace: str | None = None) -> tuple[str | None, dict[str, Any]]:
    """Validate the observed identity and normalize only type, selector and named ports."""
    meta = value.get("metadata") if isinstance(value, dict) else None
    observed_namespace = meta.get("namespace") if isinstance(meta, dict) else None
    if (not isinstance(meta, dict) or meta.get("name") != name
            or value.get("apiVersion") != "v1" or value.get("kind") != "Service"
            or ("namespace" in meta and (not isinstance(observed_namespace, str)
                                         or not is_kubernetes_container(observed_namespace)))
            or (namespace is not None and observed_namespace != namespace)):
        raise _unavailable()
    spec = value.get("spec")
    if not isinstance(spec, dict):
        raise _unavailable()
    service_type = spec.get("type", "ClusterIP")
    selector = spec.get("selector")
    ports = spec.get("ports")
    if (service_type not in ("ClusterIP", "NodePort", "LoadBalancer")
            or not isinstance(selector, dict) or not 1 <= len(selector) <= 64
            or any(not isinstance(k, str) or not 1 <= len(k) <= 317
                   or not isinstance(v, str) or len(v) > 63
                   or any(ord(char) < 33 or ord(char) > 126 for char in k + v)
                   for k, v in selector.items())
            or not isinstance(ports, list) or not 1 <= len(ports) <= 64):
        raise _unavailable()
    by_name = {}
    for row in ports:
        if not isinstance(row, dict):
            raise _unavailable()
        key, number = row.get("name"), row.get("port")
        protocol, target = row.get("protocol", "TCP"), row.get("targetPort", number)
        if (not isinstance(key, str) or not is_kubernetes_container(key) or key in by_name
                or not _port_number(number) or protocol not in ("TCP", "UDP", "SCTP") or not _target_port(target)):
            raise _unavailable()
        by_name[key] = {"name": key, "port": number, "protocol": protocol, "targetPort": target}
    return observed_namespace, {
        "type": service_type, "selector": selector, "ports": [by_name[key] for key in sorted(by_name)],
    }


class _ManifestLoader(yaml.SafeLoader):
    """Accept bounded static YAML without ambiguous keys or dynamic YAML features."""

    def __init__(self, stream: str):
        super().__init__(stream)
        self._nodes_left = 4096
        self._depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        self._nodes_left -= 1
        if (self._nodes_left < 0 or self._depth >= 32 or isinstance(event, yaml.AliasEvent)
                or getattr(event, "anchor", None) is not None or getattr(event, "tag", None) is not None):
            raise ValueError("Unsupported YAML node.")
        self._depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def construct_object(self, node, deep=False):
        if node.tag == "tag:yaml.org,2002:int" and DECIMAL.fullmatch(node.value) is None:
            raise ValueError("Only ordinary decimal numbers are supported.")
        return super().construct_object(node, deep=deep)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError("Invalid or repeated YAML key.")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def manifest_service_routing(text: str, name: str) -> tuple[str | None, dict[str, Any]]:
    if len(text.encode("utf-8")) > MAX_SERVICE_MANIFEST_BYTES:
        raise _unavailable()
    found = []
    try:
        for value in yaml.load_all(text, Loader=_ManifestLoader):
            if not isinstance(value, dict) or value.get("kind") != "Service":
                continue
            metadata = value.get("metadata")
            if not isinstance(metadata, dict) or not isinstance(metadata.get("name"), str):
                raise ValueError("A Service must declare its name.")
            if metadata["name"] == name:
                found.append(value)
    except (yaml.YAMLError, ValueError, OverflowError, TypeError):
        raise _unavailable() from None
    if len(found) != 1:
        raise _unavailable()
    return service_routing(found[0], name)
