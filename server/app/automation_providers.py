"""Pluggable provider adapter registry for automation event sources."""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from .automation_sources import (
    EventTrigger,
    NormalizedEvent,
    _default_webhook_event,
    _event_from_fields,
    _normalize_github,
    _normalize_jira,
    _normalize_linear,
    _normalize_pagerduty,
    _normalize_pylon,
    _normalize_session,
    _normalize_slack,
)
from .automation_sources import example as _source_example
from .integrations import events as integration_events

Transport = Literal["webhook", "connected_webhook", "instance_push", "poll"]


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def default_dedup_key(
    delivery: str,
    context: Mapping[str, Any] | None,
    *,
    endpoint: str = "",
    instance_id: str | None = None,
) -> str:
    return delivery


def gitlab_dedup_key(
    delivery: str,
    context: Mapping[str, Any] | None,
    *,
    endpoint: str = "",
    instance_id: str | None = None,
) -> str:
    if endpoint and context and (note_id := context.get("note_id")):
        return "gitlab:note:" + _digest([endpoint, context["repository_id"], note_id])
    return delivery


def planfix_dedup_key(
    delivery: str,
    context: Mapping[str, Any] | None,
    *,
    endpoint: str = "",
    instance_id: str | None = None,
) -> str:
    if context and "inputs" in context and isinstance(context["inputs"], Mapping):
        inputs = context["inputs"]
        return (
            f"planfix:{instance_id}:{inputs['project_id']}:"
            f"{inputs['task_id']}:{inputs['transition_id']}"
        )
    return delivery


def mapped_webhook_dedup_key(
    delivery: str,
    context: Mapping[str, Any] | None,
    *,
    endpoint: str = "",
    instance_id: str | None = None,
) -> str:
    if context and "inputs" in context and "resource" in context and "version" in context:
        return "mapped-webhook:" + _digest([context["resource"], context["version"]])
    return delivery


class DedupKeyFn(Protocol):
    def __call__(
        self,
        delivery: str,
        context: Mapping[str, Any] | None,
        *,
        endpoint: str = ...,
        instance_id: str | None = ...,
    ) -> str: ...


@dataclass(frozen=True)
class ProviderAdapter:
    """Contract every event source connector satisfies without editing core routing."""

    name: str
    transport: Transport
    extract: Callable[[EventTrigger, dict[str, Any], str], NormalizedEvent | None]
    dedup_key: DedupKeyFn = default_dedup_key
    example: Callable[[EventTrigger, str], dict[str, Any]] = lambda trigger, endpoint: _source_example(
        trigger, endpoint=endpoint,
    )
    event_header: Callable[[EventTrigger], str] = lambda trigger: ""
    secret_required: bool = False

    @property
    def uses_receiver(self) -> bool:
        return self.transport in {"webhook", "connected_webhook"}


def _wrap_fields(handler: Callable[[EventTrigger, dict[str, Any]], Any]):
    def _extract(trigger: EventTrigger, payload: dict[str, Any], event_header: str) -> NormalizedEvent | None:
        fields = handler(trigger, payload)
        return _event_from_fields(trigger, fields, payload) if fields is not None else None

    return _extract


def _extract_github(trigger: EventTrigger, payload: dict[str, Any], event_header: str) -> NormalizedEvent | None:
    fields = _normalize_github(trigger, payload, event_header)
    return _event_from_fields(trigger, fields, payload) if fields is not None else None


def _extract_gitlab(trigger: EventTrigger, payload: dict[str, Any], event_header: str) -> NormalizedEvent | None:
    return integration_events.gitlab_extract(trigger, payload)


def _extract_youtrack(trigger: EventTrigger, payload: dict[str, Any], event_header: str) -> NormalizedEvent | None:
    return integration_events.youtrack_extract(trigger, payload)


def _extract_planfix(trigger: EventTrigger, payload: dict[str, Any], event_header: str) -> NormalizedEvent | None:
    from .automation_sources import _mapped_webhook, _planfix_context

    mapped = _mapped_webhook(trigger, payload)
    if mapped is None:
        return None
    context = _planfix_context(trigger, mapped)
    if context is None:
        return None
    return NormalizedEvent(
        provider="planfix",
        event_type=str(context["event"]),
        resource_type="task",
        resource_id=str(context["item"]),
        text_fields={"title": str(context["title"])},
        payload={"inputs": dict(context["inputs"])},
    )


def _extract_webhook(trigger: EventTrigger, payload: dict[str, Any], event_header: str) -> NormalizedEvent | None:
    if trigger.webhook_connector is not None:
        return trigger.webhook_connector.extract(trigger.event, payload)
    if trigger.webhook_envelope is not None:
        return trigger.webhook_envelope.extract(payload, provider=trigger.provider, default_event=trigger.event)
    return _default_webhook_event(trigger, payload, payload)


PROVIDERS: dict[str, ProviderAdapter] = {
    "session": ProviderAdapter(name="session", transport="poll", extract=_wrap_fields(_normalize_session)),
    "slack": ProviderAdapter(name="slack", transport="instance_push", extract=_wrap_fields(_normalize_slack)),
    "youtrack": ProviderAdapter(name="youtrack", transport="poll", extract=_extract_youtrack),
    "gitlab": ProviderAdapter(
        name="gitlab", transport="connected_webhook", extract=_extract_gitlab, dedup_key=gitlab_dedup_key,
    ),
    "planfix": ProviderAdapter(
        name="planfix", transport="connected_webhook", extract=_extract_planfix, dedup_key=planfix_dedup_key,
    ),
    "github": ProviderAdapter(
        name="github", transport="webhook", extract=_extract_github,
        event_header=lambda trigger: trigger.event.split(".")[0],
    ),
    "linear": ProviderAdapter(
        name="linear", transport="webhook", extract=_wrap_fields(_normalize_linear), secret_required=True,
    ),
    "jira": ProviderAdapter(name="jira", transport="webhook", extract=_wrap_fields(_normalize_jira)),
    "pylon": ProviderAdapter(name="pylon", transport="webhook", extract=_wrap_fields(_normalize_pylon)),
    "pagerduty": ProviderAdapter(
        name="pagerduty", transport="webhook", extract=_wrap_fields(_normalize_pagerduty), secret_required=True,
    ),
    "webhook": ProviderAdapter(
        name="webhook", transport="webhook", extract=_extract_webhook, dedup_key=mapped_webhook_dedup_key,
    ),
}


def register_provider(adapter: ProviderAdapter) -> None:
    """Register or replace a provider adapter in the central registry."""
    PROVIDERS[adapter.name] = adapter


def get_provider(name: str) -> ProviderAdapter | None:
    return PROVIDERS.get(name)


def providers_by_transport(transport: Transport) -> frozenset[str]:
    return frozenset(name for name, adapter in PROVIDERS.items() if adapter.transport == transport)
