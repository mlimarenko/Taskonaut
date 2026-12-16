"""Project live events for the UI and replay completed model streams in the workflow."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, is_dataclass, replace

from pydantic_ai import CapabilityEvent, RunContext
from pydantic_ai.durable_exec._utils import StreamedActivityResult
from pydantic_ai.durable_exec.temporal import TemporalDurability, workflow_stream_event_handler
from pydantic_ai.messages import (
    AgentStreamEvent,
    FinalResultEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelResponsePart,
    ModelResponseStreamEvent,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    ThinkingPartDelta,
    ToolCallPartDelta,
)
from pydantic_ai.models import ModelRequestParameters
from temporalio.contrib.workflow_streams import WorkflowStream

from .commentary import public_text_phase
from .contracts import RunScope

PUBLIC_TOPIC = "taskonaut-public"
PUBLIC_STREAM_VERSION = "taskonaut-workflow-public-events-v1"
PUBLIC_UPDATE_PREFIXES = ("Plan", "Delegation", "AskUser", "EnqueuedMessages")
_public_stream: ContextVar[WorkflowStream | None] = ContextVar("taskonaut_public_stream", default=None)


class StreamReplayDurability(TemporalDurability[RunScope]):
    """Reduce compatible deltas only after the live activity has completed."""

    async def _load_streamed_activity_result(
        self, result: object, model_request_parameters: ModelRequestParameters,
    ) -> StreamedActivityResult:
        loaded = await super()._load_streamed_activity_result(result, model_request_parameters)
        events: list[ModelResponseStreamEvent] = []
        pending: PartDeltaEvent | None = None
        chunks: list[str] = []

        def flush() -> None:
            nonlocal pending
            if pending is not None:
                if len(chunks) > 1:
                    if type(pending.delta) is ThinkingPartDelta:
                        delta = replace(pending.delta, content_delta="".join(chunks))
                    else:
                        delta = replace(pending.delta, args_delta="".join(chunks))
                    pending = replace(pending, delta=delta)
                events.append(pending)
                pending = None
                chunks.clear()

        for event in loaded.events:
            if type(event) is not PartDeltaEvent:
                flush()
                events.append(event)
                continue
            delta = event.delta
            if (
                type(delta) is ThinkingPartDelta and delta.content_delta is not None
                and delta.signature_delta is None and delta.provider_name is None and delta.provider_details is None
            ):
                chunk = delta.content_delta
            elif (
                type(delta) is ToolCallPartDelta and type(delta.args_delta) is str and delta.tool_call_id
                # Reject names and any additional metadata, including future fields.
                and delta == ToolCallPartDelta(args_delta=delta.args_delta, tool_call_id=delta.tool_call_id)
            ):
                chunk = delta.args_delta
            else:
                flush()
                events.append(event)
                continue
            if pending is not None and (
                pending.index != event.index or type(pending.delta) is not type(delta)
                or (type(delta) is ToolCallPartDelta and pending.delta.tool_call_id != delta.tool_call_id)
            ):
                flush()
            if pending is None:
                pending = event
            chunks.append(chunk)
        flush()
        return replace(loaded, events=events)


@asynccontextmanager
async def public_event_sink(stream: WorkflowStream) -> AsyncIterator[None]:
    """Use the workflow's existing SDK stream; never share it across runs."""
    token = _public_stream.set(stream)
    try:
        yield
    finally:
        _public_stream.reset(token)


def public_workflow_event(event: AgentStreamEvent) -> bool:
    return isinstance(event, (FunctionToolCallEvent, FunctionToolResultEvent)) or (
        is_dataclass(event) and not isinstance(event, type)
        and type(event).__name__.startswith(PUBLIC_UPDATE_PREFIXES)
    )


def publish_workflow_event(event: AgentStreamEvent) -> None:
    stream = _public_stream.get()
    if stream is None:
        raise RuntimeError("The workflow's public event stream is not bound.")
    # Public Temporal SDK API: replay rebuilds the same ordered stream without
    # scheduling an activity and signaling its event back to this workflow.
    stream.topic(PUBLIC_TOPIC).publish(event)


def public_text_part(part: ModelResponsePart) -> bool:
    return part.part_kind == "text" and public_text_phase(part.provider_details)


class PublicTextParts:
    """Admission of the root's public text parts, shared by start, delta and end.

    A provider announces the phase on the part that opens an index; the deltas
    and the end that follow usually omit it, so they inherit that decision.
    Thinking parts, output-tool deltas and every other part kind are not text.
    """

    def __init__(self) -> None:
        self._admitted: set[int] = set()

    def admits(self, event: AgentStreamEvent) -> bool:
        if isinstance(event, PartStartEvent):
            if public_text_part(event.part):
                self._admitted.add(event.index)
                return True
            self._admitted.discard(event.index)
            return False
        if isinstance(event, PartEndEvent):
            admitted = event.index in self._admitted
            self._admitted.discard(event.index)
            return admitted and public_text_part(event.part)
        if isinstance(event, PartDeltaEvent):
            if event.delta.part_delta_kind != "text" or not public_text_phase(event.delta.provider_details):
                self._admitted.discard(event.index)
                return False
            return event.index in self._admitted
        return False


@dataclass(kw_only=True)
class ResponseStart(CapabilityEvent, namespace="taskonaut_ui", name="response_start"):
    run_id: str
    step: int


async def root_events(
    ctx: RunContext[RunScope], stream: AsyncIterable[AgentStreamEvent],
) -> AsyncIterator[AgentStreamEvent]:
    """Child events stay with the child; response indices are scoped by step."""
    started = False
    text = PublicTextParts()
    async for event in stream:
        if ctx.run_id != ctx.deps.root_run_id:
            continue
        if not started and isinstance(event, (PartStartEvent, PartDeltaEvent, PartEndEvent, FinalResultEvent)):
            started = True
            yield ResponseStart(run_id=ctx.deps.turn_id, step=ctx.run_step)
        if isinstance(event, (PartStartEvent, PartDeltaEvent, PartEndEvent)):
            if text.admits(event):
                yield event
        elif not ctx.deps.workflow_public_events or public_workflow_event(event):
            yield event


async def root_event_stream(ctx: RunContext[RunScope], stream: AsyncIterable[AgentStreamEvent]) -> None:
    # Keep the SDK's live model batching and the handler registered for old
    # histories. New workflow-origin events use the direct sink above.
    await workflow_stream_event_handler(PUBLIC_TOPIC)(ctx, root_events(ctx, stream))
