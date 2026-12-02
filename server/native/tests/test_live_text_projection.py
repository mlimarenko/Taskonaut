"""Only root public text reaches the live transcript and the saved projection."""

import unittest
from datetime import UTC, datetime

from pydantic_ai import RunContext
from pydantic_ai.messages import (
    FinalResultEvent,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from taskonaut.commentary import public_text_parts, saved_commentary
from taskonaut.contracts import RunScope
from taskonaut.live_events import ResponseStart, root_events
from taskonaut.presentation import public_event

RUN = "turn-1"
T0 = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def scope() -> RunScope:
    return RunScope(
        session_id="session", turn_id=RUN, actor_id="actor", model="model",
        workflow_public_events=True,
    )


def context(run_id: str) -> RunContext[RunScope]:
    return RunContext(deps=scope(), model=TestModel(), usage=RunUsage(), run_id=run_id, run_step=1)


def text_part(content: str, phase: str | None = None) -> TextPart:
    details = {"phase": phase} if phase else None
    return TextPart(content, provider_name="provider" if details else None, provider_details=details)


def start(index: int, content: str, phase: str | None = None) -> PartStartEvent:
    return PartStartEvent(index=index, part=text_part(content, phase))


def delta(index: int, content: str, phase: str | None = None) -> PartDeltaEvent:
    return PartDeltaEvent(index=index, delta=TextPartDelta(
        content, provider_name="provider" if phase else None,
        provider_details={"phase": phase} if phase else None,
    ))


def end(index: int, content: str, phase: str | None = None) -> PartEndEvent:
    return PartEndEvent(index=index, part=text_part(content, phase))


class LiveTextProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def published(self, events, run_id: str = RUN):
        async def stream():
            for event in events:
                yield event
        return [event async for event in root_events(context(run_id), stream())]

    async def frames(self, events, run_id: str = RUN):
        return [
            frame for frame in (
                public_event(event) for event in await self.published(events, run_id)
            ) if frame is not None and frame["type"] != "response_start"
        ]

    async def test_declared_phases_and_unphased_text_are_published(self):
        frames = await self.frames([
            start(0, "Checking the sources.", "commentary"),
            delta(0, " Next."),
            end(0, "Checking the sources. Next."),
            start(1, "Done.", "final_answer"),
            end(1, "Done."),
            FinalResultEvent(tool_name=None, tool_call_id=None),
        ])
        self.assertEqual(
            [(frame["type"], frame["phase"]) for frame in frames],
            [("text_start", "commentary"), ("text_delta", None), ("text_end", None),
             ("text_start", "final_answer"), ("text_end", None)],
        )
        self.assertEqual(set(frames[0]), {"type", "index", "text", "phase"})

    async def test_unsupported_phase_and_its_deltas_never_reach_the_stream(self):
        events = [
            start(0, "Weighing options.", "reasoning"),
            delta(0, " Still weighing."),
            end(0, "Weighing options. Still weighing."),
            PartStartEvent(index=1, part=ThinkingPart("private working")),
            PartDeltaEvent(index=1, delta=ThinkingPartDelta(content_delta=" more")),
            PartDeltaEvent(index=2, delta=ToolCallPartDelta(args_delta='{"path": "a.py"}')),
            delta(3, "A text delta without a public start."),
            end(3, "A text ending without a public start."),
        ]
        self.assertEqual(await self.frames(events), [])
        published = await self.published(events)
        self.assertEqual([type(event) for event in published], [ResponseStart])
        self.assertIsNone(public_event(start(0, "Weighing options.", "reasoning")))
        self.assertIsNone(public_event(PartStartEvent(index=1, part=ThinkingPart("private"))))

    async def test_unsupported_delta_cannot_return_in_the_full_end_frame(self):
        frames = await self.frames([
            start(0, "Public."),
            delta(0, " Private.", "reasoning"),
            delta(0, " Still private."),
            end(0, "Public. Private. Still private."),
        ])
        self.assertEqual([frame["text"] for frame in frames], ["Public."])

    async def test_child_run_publishes_nothing(self):
        self.assertEqual(await self.published([start(0, "Child progress.", "commentary")], "child"), [])

    async def test_saved_projection_admits_the_same_text(self):
        response = ModelResponse(
            parts=[
                text_part("Saved reasoning.", "reasoning"),
                text_part("Saved progress.", "commentary"),
                text_part("Saved answer.", "final_answer"),
                text_part("Saved unphased."),
                ToolCallPart("read_file", {"path": "a.py"}),
            ],
            run_id=RUN, timestamp=T0,
        )
        self.assertEqual(
            list(public_text_parts(response)),
            [(1, "Saved progress.", "commentary"), (2, "Saved answer.", "final_answer"),
             (3, "Saved unphased.", "commentary")],
        )
        self.assertEqual([message["text"] for message in saved_commentary([response], RUN)],
                         ["Saved progress.", "Saved unphased."])
