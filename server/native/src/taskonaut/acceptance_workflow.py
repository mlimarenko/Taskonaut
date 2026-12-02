"""Durable acceptance dispatch; models remain ordinary native TurnWorkflows."""

from datetime import timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError


@activity.defn(name="taskonaut_acceptance_step_v1")
async def acceptance_step(submission_id: str) -> bool:
    from .runtime import current

    return await current().database.acceptance.advance(submission_id)


@activity.defn(name="taskonaut_acceptance_failed_v1")
async def acceptance_failed(submission_id: str) -> None:
    from .runtime import current

    await current().database.goals.block_acceptance(
        submission_id, "Acceptance infrastructure failed before authenticated evidence could settle.",
    )


@workflow.defn(name="TaskonautAcceptanceV1")
class AcceptanceWorkflow:
    def __init__(self) -> None:
        self.wake_generation = 0
        self.wake_receipts: set[str] = set()

    @workflow.signal
    def ci_changed(self, receipt_id: str) -> None:
        # SQL admission bounds each candidate to 32 immutable wake receipts.
        # Hints never carry provider status or authorize side effects.
        if (type(receipt_id) is str and len(receipt_id) == 64 and all(c in "0123456789abcdef" for c in receipt_id)
                and receipt_id not in self.wake_receipts and len(self.wake_receipts) < 32):
            self.wake_receipts.add(receipt_id)
            self.wake_generation += 1

    @workflow.run
    async def run(self, submission_id: str) -> None:
        try:
            while True:
                generation = self.wake_generation
                if await workflow.execute_activity(
                    "taskonaut_acceptance_step_v1", submission_id, start_to_close_timeout=timedelta(minutes=3),
                    schedule_to_close_timeout=timedelta(minutes=10), result_type=bool,
                    retry_policy=RetryPolicy(maximum_attempts=5),
                ):
                    return
                # Snapshot before I/O: a signal during the activity must force
                # another authoritative observation, not disappear into a wait.
                try:
                    await workflow.wait_condition(lambda generation=generation: self.wake_generation != generation, timeout=15)
                except TimeoutError:
                    pass  # The existing 15-second durable backstop owns recovery.
        except ActivityError:
            await workflow.execute_activity(
                "taskonaut_acceptance_failed_v1", submission_id, start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=0),
            )


async def dispatch_acceptance(runtime) -> None:
    from sqlalchemy import select, update
    from temporalio.common import WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from .acceptance_models import AcceptanceDispatch

    async with runtime.database.sessions() as db:
        pending = list(await db.scalars(select(AcceptanceDispatch.submission_id).where(
            AcceptanceDispatch.state == "pending",
        ).limit(runtime.settings.temporal_dispatch_batch_size)))
    client = await runtime.connect()
    for submission_id in pending:
        try:
            await client.start_workflow(
                AcceptanceWorkflow.run, submission_id, id="acceptance:" + submission_id,
                task_queue=runtime.settings.temporal_queue, id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except WorkflowAlreadyStartedError:
            pass  # The deterministic workflow identity recovers duplicate dispatch/lost acknowledgments.
        async with runtime.database.sessions.begin() as db:
            await db.execute(update(AcceptanceDispatch).where(
                AcceptanceDispatch.submission_id == submission_id, AcceptanceDispatch.state == "pending",
            ).values(state="dispatched"))
