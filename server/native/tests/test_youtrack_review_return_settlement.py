"""Exercise the two terminal outcomes of a single authorized review return."""

from dataclasses import replace
from importlib.util import find_spec
from unittest import skipUnless

from native.tests import test_gitlab_issue_proof as issue_proof
from native.tests import test_reviewed_merge as reviewed_merge
from native.tests import test_youtrack_direct_goal_settlement as direct_settlement
from sqlalchemy import select

from taskonaut.acceptance_contracts import DeliverySubject
from taskonaut.acceptance_models import AcceptanceDispatch
from taskonaut.acceptance_service import ReviewOpinion
from taskonaut.connector_effects import ConnectorBinding
from taskonaut.contracts import RunScope
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.integrations.delivery_review_return import RELEASE_PREFIX, REPAIR_PREFIX, repair_pin
from taskonaut.models import Message, ProductTurnAuthority, Session, Turn
from taskonaut.product_identity import ProductGrant

ISSUE = direct_settlement.ISSUE
PROJECT = direct_settlement.PROJECT
FILE_PATH = reviewed_merge.FILE_PATH
SUCCESSOR = "e" * 40
SECOND_PIPELINE = 12
SECOND_CLAIM_COMMENT = "7-20"
SECOND_REVIEWER = "reviewer-2"
SECOND_REVIEW_TURN = "review-2"
THIRD_SHA = "f" * 40
THIRD_PIPELINE = 13
THIRD_CLAIM_COMMENT = "7-30"
THIRD_REVIEWER = "reviewer-3"
THIRD_REVIEW_TURN = "review-3"


class ReviewReturnSettlement:
    async def generate_returned_repair(self, review_return="once"):
        goals = self.database.goals
        goals.acceptance_owner_direction.side_effect = type(goals).acceptance_owner_direction.__get__(goals)
        submission, release = await self.pending_review_release(review_return)
        await self.finish_release(release, direct_settlement.CLAIM_COMMENT)
        self.assertTrue(await self.service.replay(submission))
        repair, = await direct_settlement.ReviewReleaseEntry.release_turns(self, REPAIR_PREFIX + submission)
        return submission, repair

    async def finish_release(self, release, comment):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.status = "idle"
            (await db.get(Goal, "session")).tokens_used = 42
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, release.id)
        prepared = await self.database.prepare(release.id)
        await self.execute_stop(
            prepared.scope, self.youtrack_grant, {"issue_id": ISSUE, "project": PROJECT}, claim_comment=comment,
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, release.id)
            turn.status, turn.result_accepted, turn.result_fingerprint = "saving", True, "release"
        await self.database.answers.settle(release.id)
        await self.database.answers.settle(release.id)

    async def open_repair_review(self, repair, *, sha, pipeline_id, claim_comment, claim_at,
                                 reviewer_id, reviewer_turn_id, call_id):
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            generation = goal.generation
            contract = self.database.goals.contract(goal)
            graph, _ = await self.database.graphs.binding(db, repair.id)
            graphs = self.database.graphs
            _, definition, _ = await graphs.definition_for(db, repair.id)
            key = "taskonaut.review_return"
            for run_id, expected in (("turn", False), (repair.id, True)):
                self.assertEqual(await graphs.root_input_values(db, run_id, definition, {key}), {key: expected})
            authority_id = self.database.graphs.root_authority_identity(repair.id)
            pin = await repair_pin(self.database, db, repair)
            subject = DeliverySubject.model_validate(pin["subject"])
        repair_scope = replace(
            self.scope, turn_id=repair.id, goal_generation=generation, goal_contract=contract,
            graph=graph, authority_id=authority_id,
        )
        binding = ConnectorBinding(
            scope=repair_scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id=f"{repair.id}:visit:1", call_id="visit_1", input_id=repair.id,
        )
        await self.seed_claim(
            effect_id=binding.effect_id(), turn=repair.id, comment=claim_comment,
            created_at=claim_at, settled_at=claim_at, scope=repair_scope,
        )
        fixture = issue_proof.ProofFixtureBase()
        fixture.database, fixture.security = self.database, self.security
        fixture.live_grants = repair_scope.grants
        fixture.gitlab_grant = next(grant for grant in repair_scope.grants if grant.id == subject.grant_id)
        await fixture.seed_commit(
            scope=repair_scope, commit_id=sha, parent=subject.sha,
            branch=subject.source_branch, project=subject.project_id, creates_branch=False,
        )
        self.transport.mr_sha = self.transport.source_head = self.transport.observed_sha = sha
        self.transport.pipeline_id = self.transport.observed_pipeline_id = pipeline_id
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.active_turn, session.status = repair.id, "running"
            (await db.get(Turn, repair.id)).status = "running"
        submission = await self.service.submit(
            repair_scope, run_id=repair_scope.root_run_id, call_id=call_id,
            input_id=repair.id, sha=sha, report="repair report", evidence=(),
            merge_request_iid=7,
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, repair.id)
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "repair-origin"
            binding_row = await db.get(GoalTurn, repair.id)
            binding_row.settled, binding_row.decision = True, "complete"
            session = await db.get(Session, "session")
            session.active_turn = None
            db.add(Session(
                id=reviewer_id, owner_id="owner", model=self.settings.default_model,
                visibility="private", surface="web", status="running",
                active_turn=reviewer_turn_id,
            ))
            await db.flush()
            db.add(Turn(
                id=reviewer_turn_id, session_id=reviewer_id, actor_id="owner",
                model=self.settings.default_model, status="running",
                request_key=reviewer_turn_id, request_fingerprint=reviewer_turn_id,
                prompt=self.security.seal("review"), workflow_id=reviewer_turn_id,
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id=reviewer_turn_id, session_id="session", generation=generation,
                contract_snapshot=self.security.seal(contract.model_dump_json()),
            ))
            db.add(ProductTurnAuthority(
                turn_id=reviewer_turn_id, actor_id="owner", authority_version="1",
            ))
            await db.flush()
            dispatch = await db.get(AcceptanceDispatch, submission)
            dispatch.reviewer_session_id = reviewer_id
            dispatch.reviewer_turn_id = reviewer_turn_id
            dispatch.state = "reviewing"
        reviewer_scope = RunScope(
            reviewer_id, reviewer_turn_id, "owner", self.settings.default_model,
            repair_scope.grants, "private", "web",
        )
        reviewer_scope.goal_generation = generation
        reviewer_scope.goal_contract = contract
        reviewer_scope.product_grant = ProductGrant("owner", "1")
        reviewer_scope.acceptance_review_id = submission
        reviewer_scope.delegation_depth = 1
        return submission, reviewer_scope

    async def open_returned_review(self, review_return="once"):
        first_submission, repair = await self.generate_returned_repair(review_return)
        second, reviewer_scope = await self.open_repair_review(
            repair, sha=SUCCESSOR, pipeline_id=SECOND_PIPELINE,
            claim_comment=SECOND_CLAIM_COMMENT, claim_at="2026-12-16T10:00:00+00:00",
            reviewer_id=SECOND_REVIEWER, reviewer_turn_id=SECOND_REVIEW_TURN, call_id="repair-call",
        )
        return first_submission, repair, second, reviewer_scope

    async def admit_next_repair_after_refusal(self, review_return="repeated"):
        _first, repair, second, reviewer = await self.open_returned_review(review_return)
        await self.finish_review_turn(reviewer, ReviewOpinion(outcome="changes_requested", reason="Still incomplete."))
        self.assertTrue(await self.service.advance(second))
        turns = direct_settlement.ReviewReleaseEntry.release_turns
        release, = await turns(self, RELEASE_PREFIX + second)
        await self.finish_release(release, SECOND_CLAIM_COMMENT)
        self.assertTrue(await self.service.replay(second))
        next_repair, = await turns(self, REPAIR_PREFIX + second)
        return repair, next_repair

    async def finish_review_turn(self, scope, opinion):
        await self.service.opinion(scope, opinion, input_id=scope.turn_id)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, scope.turn_id)
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "review-2-fp"
            session = await db.get(Session, scope.session_id)
            session.active_turn = None

    async def accept_review_turn(self, scope):
        await self.read_review_file(scope, path=FILE_PATH)
        await self.finish_review_turn(
            scope, ReviewOpinion(outcome="accepted", reason="Accepted the confirmed successor."),
        )

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_generated_repair_second_submission_settles_review_only(self):
        first, repair, second, reviewer = await self.open_returned_review()
        self.assertNotEqual(first, second)
        async with self.database.sessions() as db:
            owner_message = await db.scalar(select(Message).where(Message.identity == "user:turn"))
            repair_message = await db.scalar(select(Message).where(Message.identity == f"goal:{repair.id}"))
            goal = await db.get(Goal, "session")
            self.assertEqual((owner_message.turn_id, owner_message.role, owner_message.author_id),
                             ("turn", "user", "owner"))
            self.assertEqual((repair_message.turn_id, repair_message.role, repair_message.author_id),
                             (repair.id, "system", None))
            self.assertEqual((goal.source_turn_id, goal.generation), (repair.id, 2))
        await self.accept_review_turn(reviewer)
        self.assertTrue(await self.service.advance(second))
        async with self.database.sessions() as db:
            final = await self.service.final(db, second)
            self.assertTrue(final.accepted, final.gaps)
            self.assertEqual((await db.get(Goal, "session")).status, "complete")
        await self.add_settlement_turn()
        result = await self.settle(second)
        decision = result["decision"]
        self.assertEqual(result["comment_id"], SECOND_CLAIM_COMMENT)
        self.assertTrue(decision.direct_goal)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.tracker_completion_stage, "review")
        self.assertEqual((decision.root_turn_id, decision.claim_turn_id), (repair.id, repair.id))
        self.assertEqual((decision.issue_id, decision.claim_comment_id), (ISSUE, SECOND_CLAIM_COMMENT))
        self.assertEqual(decision.sha, SUCCESSOR)
        self.assertEqual(decision.reviewer_session_id, SECOND_REVIEWER)

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_second_refusal_releases_only_the_new_claim_without_a_third_attempt(self):
        first, repair, second, reviewer = await self.open_returned_review()
        await self.finish_review_turn(reviewer, ReviewOpinion(outcome="changes_requested", reason="Still incomplete."))
        self.assertTrue(await self.service.advance(second))
        turns = direct_settlement.ReviewReleaseEntry.release_turns
        release, = await turns(self, RELEASE_PREFIX + second)
        await self.finish_release(release, SECOND_CLAIM_COMMENT)
        self.assertTrue(await self.service.replay(second))
        self.assertEqual([t.id for t in await turns(self, RELEASE_PREFIX + second)], [release.id])
        self.assertEqual(await turns(self, REPAIR_PREFIX + second), [])
        self.assertEqual([t.id for t in await turns(self, REPAIR_PREFIX + first)], [repair.id])
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.source_turn_id, goal.generation, goal.status), (repair.id, 2, "blocked"))

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_repeated_review_return_admits_next_repair_after_second_refusal(self):
        _first, repair, second, reviewer = await self.open_returned_review("repeated")
        await self.finish_review_turn(reviewer, ReviewOpinion(outcome="changes_requested", reason="Still incomplete."))
        self.assertTrue(await self.service.advance(second))
        turns = direct_settlement.ReviewReleaseEntry.release_turns
        release, = await turns(self, RELEASE_PREFIX + second)
        await self.finish_release(release, SECOND_CLAIM_COMMENT)
        self.assertTrue(await self.service.replay(second))
        next_repair, = await turns(self, REPAIR_PREFIX + second)
        self.assertNotEqual(next_repair.id, repair.id)
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.source_turn_id, goal.generation), (next_repair.id, 3))
            pin = await repair_pin(self.database, db, next_repair)
            from taskonaut.integrations.youtrack_delivery import require_web_goal_input

            actor = await self.database.goals.saved_actor(db, goal)
            await require_web_goal_input(
                self.database, db, actor, await db.get(Session, "session"), next_repair.id,
            )
        self.assertEqual(pin["source_turn_id"], repair.id)

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_repeated_review_return_third_submission_settles_review(self):
        repair, next_repair = await self.admit_next_repair_after_refusal("repeated")
        self.assertNotEqual(next_repair.id, repair.id)
        third, reviewer = await self.open_repair_review(
            next_repair, sha=THIRD_SHA, pipeline_id=THIRD_PIPELINE,
            claim_comment=THIRD_CLAIM_COMMENT, claim_at="2026-12-17T10:00:00+00:00",
            reviewer_id=THIRD_REVIEWER, reviewer_turn_id=THIRD_REVIEW_TURN, call_id="repair-call-2",
        )
        await self.accept_review_turn(reviewer)
        self.assertTrue(await self.service.advance(third))
        async with self.database.sessions() as db:
            final = await self.service.final(db, third)
            self.assertTrue(final.accepted, final.gaps)
            self.assertEqual((await db.get(Goal, "session")).status, "complete")
        await self.add_settlement_turn()
        result = await self.settle(third)
        decision = result["decision"]
        self.assertEqual(result["comment_id"], THIRD_CLAIM_COMMENT)
        self.assertTrue(decision.direct_goal)
        self.assertTrue(decision.accepted)
        self.assertEqual((decision.root_turn_id, decision.claim_turn_id), (next_repair.id, next_repair.id))
        self.assertEqual((decision.issue_id, decision.claim_comment_id), (ISSUE, THIRD_CLAIM_COMMENT))
        self.assertEqual(decision.sha, THIRD_SHA)
        self.assertEqual(decision.reviewer_session_id, THIRD_REVIEWER)

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_repeated_review_return_third_refusal_admits_fourth_repair(self):
        _repair, next_repair = await self.admit_next_repair_after_refusal("repeated")
        third, reviewer = await self.open_repair_review(
            next_repair, sha=THIRD_SHA, pipeline_id=THIRD_PIPELINE,
            claim_comment=THIRD_CLAIM_COMMENT, claim_at="2026-12-17T10:00:00+00:00",
            reviewer_id=THIRD_REVIEWER, reviewer_turn_id=THIRD_REVIEW_TURN, call_id="repair-call-2",
        )
        await self.finish_review_turn(reviewer, ReviewOpinion(outcome="changes_requested", reason="Incomplete again."))
        self.assertTrue(await self.service.advance(third))
        turns = direct_settlement.ReviewReleaseEntry.release_turns
        release, = await turns(self, RELEASE_PREFIX + third)
        await self.finish_release(release, THIRD_CLAIM_COMMENT)
        self.assertTrue(await self.service.replay(third))
        fourth, = await turns(self, REPAIR_PREFIX + third)
        self.assertNotEqual(fourth.id, next_repair.id)
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.source_turn_id, goal.generation), (fourth.id, 4))
            pin = await repair_pin(self.database, db, fourth)
            from taskonaut.integrations.youtrack_delivery import require_web_goal_input

            actor = await self.database.goals.saved_actor(db, goal)
            await require_web_goal_input(
                self.database, db, actor, await db.get(Session, "session"), fourth.id,
            )
        self.assertEqual(pin["source_turn_id"], next_repair.id)
