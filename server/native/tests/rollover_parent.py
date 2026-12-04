"""Minimal canonical parent for the isolated root-visit rollover test."""

from temporalio import workflow


@workflow.defn(name="TestRootTurnParent")
class RootTurnParent:
    @workflow.run
    async def run(self, turn_id: str, ordinal: int) -> dict:
        with workflow.unsafe.imports_passed_through():
            from taskonaut.workflow import TurnWorkflow

        handle = await workflow.start_child_workflow(
            TurnWorkflow.run,
            args=[turn_id, None, None, ordinal],
            id=TurnWorkflow.root_visit_workflow_id(turn_id, ordinal),
            task_queue=workflow.info().task_queue,
        )
        return await handle
