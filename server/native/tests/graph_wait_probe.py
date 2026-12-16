"""Minimal workflow probing the graph wait activity protocol across a Temporal worker."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@workflow.defn(name="TestGraphWaitActivityProtocol")
class GraphWaitActivityProtocolWorkflow:
    @workflow.run
    async def run(self, scope: dict, deadline: str) -> list[str]:
        outcomes = []
        for name, args in (
            ("taskonaut_advance_graph_wait_v1", [scope, "input"]),
            ("taskonaut_advance_graph_wait_deadline_v1", [scope, "input", deadline]),
            ("taskonaut_recover_graph_wait_v1", [scope, "input"]),
            ("taskonaut_recover_graph_wait_deadline_v1", [scope, "input", deadline]),
        ):
            decision = await workflow.execute_activity(
                name, args=args, start_to_close_timeout=timedelta(seconds=10),
                schedule_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            result = decision.get("result")
            outcomes.append(result["outcome"] if result is not None else decision["kind"])
        return outcomes
