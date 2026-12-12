"""A retried settled root completion returns its receipt without new writes."""

import json
import unittest
from dataclasses import replace

import test_graph_dag_execution as graph_fixture
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import func, select

from taskonaut.agent_graph_contracts import NodeResult
from taskonaut.agent_graph_models import AgentGraphReservation
from taskonaut.models import Event, Session, User

TURN = "root"


class SettledCompletionTests(unittest.IsolatedAsyncioTestCase):
    """Reuse the owner's published fork/join fixture without inheriting its tests."""

    asyncSetUp = graph_fixture.ForkJoinExecutionTests.asyncSetUp
    asyncTearDown = graph_fixture.ForkJoinExecutionTests.asyncTearDown
    publish = graph_fixture.ForkJoinExecutionTests.publish
    admit = graph_fixture.ForkJoinExecutionTests.admit
    prepare = graph_fixture.ForkJoinExecutionTests.prepare
    rows = graph_fixture.ForkJoinExecutionTests.rows

    async def settled_start(self):
        await self.publish()
        await self.admit(TURN)
        await self.graphs.frontier(TURN, self.objects)
        start = await self.prepare(TURN, 1)
        result = NodeResult(
            outcome="ready", summary="Ready.", data={"brief": "entry brief value"},
        )
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=start.scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(start.scope, result, conversation, self.objects))
        return start, result, conversation

    async def snapshot(self):
        visits, run = await self.rows(TURN)
        async with self.database.sessions() as db:
            reservations = await db.scalar(
                select(func.count()).select_from(AgentGraphReservation),
            )
        return (
            tuple(
                (visit.ordinal, visit.node_id, visit.output, visit.output_digest,
                 visit.conversation_ref, visit.next_visit)
                for visit in visits
            ),
            (run.visit, run.transitions, run.state),
            reservations,
        )

    async def test_duplicate_completion_returns_the_existing_receipt(self):
        start, result, conversation = await self.settled_start()
        before = await self.snapshot()

        second = await self.graphs.complete(
            start.scope, result, conversation, self.objects,
        )

        self.assertFalse(second)
        self.assertEqual(await self.snapshot(), before)

    async def test_completion_records_one_bound_finish_receipt(self):
        start, result, conversation = await self.settled_start()
        identity = f"graph_visit_finished:{TURN}:{start.scope.graph.visit}"
        async with self.database.sessions() as db:
            before = list((await db.scalars(select(Event).where(Event.identity == identity))).all())

        self.assertEqual(len(before), 1)
        binding = json.loads(self.security.unseal(before[0].content))
        self.assertEqual((binding["run_id"], binding["ordinal"]), (TURN, start.scope.graph.visit))
        self.assertEqual(binding["finished_at"], before[0].created_at)
        self.assertEqual(set(binding), {"run_id", "ordinal", "finished_at"})
        self.assertNotIn(result.summary, json.dumps(binding))

        self.assertFalse(await self.graphs.complete(
            start.scope, result, conversation, self.objects,
        ))
        async with self.database.sessions() as db:
            after = list((await db.scalars(select(Event).where(Event.identity == identity))).all())
        self.assertEqual(
            [(row.created_at, row.content) for row in after],
            [(row.created_at, row.content) for row in before],
        )

    async def test_changed_result_is_refused_without_writing(self):
        start, result, conversation = await self.settled_start()
        before = await self.snapshot()
        changed = NodeResult(
            outcome="ready", summary="A different completion.", data=result.data,
        )

        with self.assertRaises(PermissionError) as error:
            await self.graphs.complete(start.scope, changed, conversation, self.objects)

        self.assertIn("another outcome", str(error.exception))
        self.assertEqual(await self.snapshot(), before)
        # The unchanged retry still returns the original receipt.
        self.assertFalse(await self.graphs.complete(
            start.scope, result, conversation, self.objects,
        ))

    async def test_substituted_binding_model_requester_and_root_are_refused(self):
        start, result, conversation = await self.settled_start()
        async with self.database.sessions.begin() as db:
            db.add(Session(
                id="other-session", owner_id="admin", model=start.scope.model,
                visibility="private", surface="web", status="running",
            ))
        before = await self.snapshot()
        cases = (
            replace(start.scope, model="another-model"),
            replace(start.scope, graph=start.scope.graph.model_copy(
                update={"policy_digest": "f" * 64},
            )),
            replace(start.scope, graph=start.scope.graph.model_copy(update={"run_id": "other-root"})),
            replace(start.scope, authority_id=None),
            replace(start.scope, authority_id="ghost"),
            replace(start.scope, actor_id="ghost"),
            replace(start.scope, session_id="other-session"),
        )

        for scope in cases:
            with self.assertRaises(PermissionError):
                await self.graphs.complete(scope, result, conversation, self.objects)

        self.assertEqual(await self.snapshot(), before)
        async with self.database.sessions.begin() as db:
            admin = await db.get(User, "admin")
            admin.enabled = False
        with self.assertRaises(PermissionError):
            await self.graphs.complete(start.scope, result, conversation, self.objects)

    async def test_revoked_root_authority_is_refused(self):
        start, result, conversation = await self.settled_start()
        before = await self.snapshot()
        async with self.database.sessions.begin() as db:
            admin = await db.get(User, "admin")
            admin.role = "viewer"

        with self.assertRaises(PermissionError):
            await self.graphs.complete(start.scope, result, conversation, self.objects)

        self.assertEqual(await self.snapshot(), before)
