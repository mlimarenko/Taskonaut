"""Host-only verification of an accepted answer against Temporal history."""

import json

from cryptography.fernet import InvalidToken
from temporalio.api.enums.v1 import ContinueAsNewInitiator, EventType
from temporalio.client import WorkflowExecutionStatus

from .answer_settlement import answer_fingerprint
from .contracts import CompletedTurn

MAX_HISTORY_RUNS = 512
MAX_HISTORY_EVENTS = 500_000
MAX_HISTORY_BYTES = 512 * 1024 * 1024


async def verified_saved_answer(client, security, turn, run_id: str, *, recovery=None) -> dict:
    """Prove that the current workflow chain saved this exact accepted turn."""
    try:
        return await _verified_saved_answer(client, security, turn, run_id, recovery)
    except (ValueError, TypeError, KeyError, IndexError, UnicodeError, InvalidToken):
        raise PermissionError("Saved answer history could not be verified.") from None


async def _verified_saved_answer(client, security, turn, run_id: str, recovery) -> dict:
    workflow_id = f"taskonaut-turn-{turn.id}"
    if recovery is not None:
        if (recovery.kind != "plan_resume" or recovery.identity != f"plan-resume:{turn.id}"
                or recovery.turn_id != turn.id or recovery.session_id != turn.session_id):
            raise ValueError
        pin = json.loads(security.unseal(recovery.content))
        if (not isinstance(pin, dict) or pin.get("workflow") != workflow_id
                or pin.get("fingerprint") != turn.request_fingerprint):
            raise ValueError
        workflow_id = f"taskonaut-plan-resume-{turn.id}"
    if (
        not isinstance(run_id, str) or not run_id
        or not turn.id or not turn.session_id or not turn.actor_id
        or turn.workflow_id != workflow_id or turn.status != "completed"
        or turn.result_accepted is not True or not turn.result_fingerprint
        or turn.result is None or turn.conversation is None
    ):
        raise ValueError

    current = client.get_workflow_handle(workflow_id)

    async def require_current():
        description = await current.describe()
        if (
            description.id != workflow_id or description.run_id != run_id
            or description.status != WorkflowExecutionStatus.COMPLETED
            or not description.raw_info.first_run_id
            or description.history_length < 1 or description.history_length > MAX_HISTORY_EVENTS
        ):
            raise ValueError
        return description.raw_info.first_run_id, description.history_length

    first_run_id, final_count = await require_current()
    seen = set()
    total_events = total_bytes = 0
    chain_run_id = run_id
    successor = None
    successor_input = None
    events = None
    terminal_types = {
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TIMED_OUT,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCELED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW,
    }
    while True:
        if chain_run_id in seen or len(seen) >= MAX_HISTORY_RUNS:
            raise ValueError
        seen.add(chain_run_id)
        handle = client.get_workflow_handle(workflow_id, run_id=chain_run_id)
        description = await handle.describe()
        expected_status = (
            WorkflowExecutionStatus.COMPLETED if successor is None
            else WorkflowExecutionStatus.CONTINUED_AS_NEW
        )
        if (
            description.id != workflow_id or description.run_id != chain_run_id
            or description.status != expected_status or description.raw_info.first_run_id != first_run_id
            or description.history_length < 1
            or total_events + description.history_length > MAX_HISTORY_EVENTS
            or (successor is None and description.history_length != final_count)
        ):
            raise ValueError
        run_events = []
        async for event in handle.fetch_history_events(page_size=256):
            total_events += 1
            total_bytes += event.ByteSize()
            if (
                total_events > MAX_HISTORY_EVENTS or total_bytes > MAX_HISTORY_BYTES
                or event.event_id != len(run_events) + 1
            ):
                raise ValueError
            run_events.append(event)
        if (
            len(run_events) != description.history_length
            or run_events[0].event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED
            or any(event.event_type in terminal_types for event in run_events[1:-1])
        ):
            raise ValueError
        start = run_events[0].workflow_execution_started_event_attributes
        if (
            start.first_execution_run_id != first_run_id
            or start.original_execution_run_id != chain_run_id
            or start.workflow_type.name != "TaskonautPydanticTurnV1"
            or (start.workflow_id and start.workflow_id != workflow_id)
            or start.attempt != 1 or start.HasField("continued_failure")
        ):
            raise ValueError
        predecessor = start.continued_execution_run_id
        if chain_run_id == first_run_id:
            if predecessor or start.initiator != ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_UNSPECIFIED:
                raise ValueError
        elif (
            not predecessor
            or start.initiator != ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW
        ):
            raise ValueError
        end = run_events[-1]
        if successor is None:
            if end.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED:
                raise ValueError
            events = run_events
        else:
            if end.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW:
                raise ValueError
            close = end.workflow_execution_continued_as_new_event_attributes
            if (
                close.new_execution_run_id != successor
                or close.initiator not in (
                    ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_UNSPECIFIED,
                    ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW,
                )
                or close.HasField("failure")
                or (close.workflow_type.name and close.workflow_type.name != "TaskonautPydanticTurnV1")
                or not close.input.payloads or close.input != successor_input
                or not 1 <= close.workflow_task_completed_event_id < end.event_id
                or run_events[close.workflow_task_completed_event_id - 1].event_type
                != EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
                or any(
                    event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
                    and event.activity_task_scheduled_event_attributes.activity_type.name == "taskonaut_save_answer_v1"
                    for event in run_events
                )
            ):
                raise ValueError
        if chain_run_id == first_run_id:
            break
        successor, successor_input, chain_run_id = chain_run_id, start.input, predecessor

    schedules = [
        event for event in events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name == "taskonaut_save_answer_v1"
    ]
    if len(schedules) != 1:
        raise ValueError
    scheduled = schedules[0]
    finished = []
    for event in events:
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            attrs = event.activity_task_completed_event_attributes
            if attrs.scheduled_event_id == scheduled.event_id:
                finished.append(event)
        elif event.event_type in (
            EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED, EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT,
            EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED,
        ):
            name = {
                EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED: "activity_task_failed_event_attributes",
                EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT: "activity_task_timed_out_event_attributes",
                EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED: "activity_task_canceled_event_attributes",
            }[event.event_type]
            if getattr(event, name).scheduled_event_id == scheduled.event_id:
                raise ValueError
    if len(finished) != 1 or finished[0].event_id <= scheduled.event_id:
        raise ValueError

    converter = client.data_converter
    inputs = scheduled.activity_task_scheduled_event_attributes.input.payloads
    outputs = finished[0].activity_task_completed_event_attributes.result.payloads
    if len(inputs) != 1 or len(outputs) != 1:
        raise ValueError
    result = (await converter.decode(inputs, [CompletedTurn]))[0]
    acknowledged = (await converter.decode(outputs))[0]
    if (
        not isinstance(result, CompletedTurn) or acknowledged is not True
        or result.scope.turn_id != turn.id or result.scope.session_id != turn.session_id
        or result.scope.actor_id != turn.actor_id or result.deferred is not False
        or result.workspace is not None
        or security.unseal(turn.result) != result.output.encode()
        or security.unseal(turn.conversation) != result.conversation.encode()
        or json.loads(turn.usage) != result.usage
    ):
        raise ValueError
    fingerprint = answer_fingerprint(
        result.scope, conversation=result.conversation, output=result.output,
        workspace=result.workspace, usage=result.usage, deferred=result.deferred,
        checkpoint_workspace=result.checkpoint_workspace,
    )
    if fingerprint != turn.result_fingerprint:
        raise ValueError
    if await require_current() != (first_run_id, final_count):
        raise ValueError
    return {
        "turn_id": turn.id, "session_id": turn.session_id, "actor_id": turn.actor_id,
        "run_id": run_id, "scheduled_event_id": scheduled.event_id,
        "completed_event_id": finished[0].event_id, "answer_fingerprint": fingerprint,
    }
