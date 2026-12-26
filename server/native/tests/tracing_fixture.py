"""Minimal workflow/activity pair for Temporal tracing checks."""

from datetime import timedelta

from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    import opentelemetry.context
    import opentelemetry.propagators.textmap  # noqa: F401

    import taskonaut.telemetry  # noqa: F401


@activity.defn
async def tracing_fixture_activity() -> str:
    return "fixture-result"


@workflow.defn
class TracingFixtureWorkflow:
    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            tracing_fixture_activity,
            start_to_close_timeout=timedelta(seconds=5),
        )
