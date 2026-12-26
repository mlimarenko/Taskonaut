"""Real ingress handlers record the declared first visit, not a mock argument.

The product run API and the ordinary chat message both go through the real
FastAPI routes and the real admission transaction on the isolated SQLite
fixture. The chosen graph starts the dialog at ``01``, the API at ``02`` and the
schedule at ``03``; each handler must leave the persisted first visit, entry and
model of its own declared step, and a source without a declaration is refused.
"""

import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from app.automation_definitions import Timing
from app.automation_sources import EventTrigger
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphConfiguration,
    GraphEntry,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphPublication,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.api import COOKIE, create_app
from taskonaut.goal_models import Goal
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, SessionPreference, Turn, User
from taskonaut.product_runs import ProductRunCreate
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

CHAT_MODEL = "ingress-chat-model"
API_MODEL = "ingress-api-model"
CRON_MODEL = "ingress-cron-model"
SUPPORT_MODEL = "ingress-support-model"
SUPPORT = "0b3f1c52-6f1d-4f0a-9d4e-2a1a7c5e8d90"
TIMING = Timing.model_validate({"frequency": "cron", "cron": "0 9 * * 1-5", "timezone": "UTC"})
EVENT = EventTrigger.model_validate({
    "provider": "pagerduty", "event": "incident.triggered",
    "service_id": "PSUPPORT", "urgency": "high",
})


def node(identity, label, model):
    return AgentNode(
        id=identity, label=label, outcomes=("done",), selection=ModelSelection(model=model),
        instructions=f"Handle {label}.",
    )


def graph(entries, *, with_api_node=True):
    nodes = [node("first", "01", CHAT_MODEL), node("cron_step", "03", CRON_MODEL),
             node("support", "04", SUPPORT_MODEL)]
    edges = [
        AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id=None),
        AgentEdge(id="cron-done", source_node_id="cron_step", on_outcome="done", target_node_id=None),
        AgentEdge(id="support-done", source_node_id="support", on_outcome="done", target_node_id=None),
    ]
    if with_api_node:
        nodes.insert(1, node("api_step", "02", API_MODEL))
        edges.insert(1, AgentEdge(
            id="api-done", source_node_id="api_step", on_outcome="done", target_node_id=None,
        ))
    return AgentGraphDefinition(
        id="ingress", name="Ingress",
        entry_node_id="first",
        entries=tuple(entries),
        nodes=tuple(nodes), edges=tuple(edges),
    )


def same_node_graph():
    return AgentGraphDefinition(
        id="same-node", name="Same node", entry_node_id="first",
        allow_entry_override=True,
        entries=(GraphEntry.model_validate({
            "id": "call", "kind": "api", "target_node_id": "first",
        }),),
        nodes=(node("first", "01", CHAT_MODEL), node("second", "02", CHAT_MODEL)),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id="second"),
            AgentEdge(id="second-done", source_node_id="second", on_outcome="done", target_node_id=None),
        ),
    )


def entries(*, api=True):
    declared = [
        GraphEntry.model_validate({
            "id": "cron", "kind": "schedule", "target_node_id": "cron_step", "schedule": TIMING,
        }),
        GraphEntry.model_validate({
            "id": "support", "kind": "event", "target_node_id": "support",
            "connection_id": SUPPORT, "event": EVENT,
        }),
    ]
    if api:
        declared.append(GraphEntry.model_validate({
            "id": "call", "kind": "api", "target_node_id": "api_step",
        }))
    return declared


class EntryIngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import httpx

        self.directory = tempfile.TemporaryDirectory(prefix="graph-entry-ingress-")
        self.addCleanup(self.directory.cleanup)
        token = Path(self.directory.name) / "runner-token"
        token.write_text("test-runner-token\n")
        self.runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model=CHAT_MODEL,
            runner_bindings=[], runner_capacity=[], runner_identity_token_file=token,
            model_routes=[
                InferenceRoute(alias=model, model=model, transport="litellm")
                for model in (CHAT_MODEL, API_MODEL, CRON_MODEL, SUPPORT_MODEL)
            ],
        ))
        self.addAsyncCleanup(self.runtime.close)
        self.runtime.settings.provision_models((CHAT_MODEL, API_MODEL, CRON_MODEL, SUPPORT_MODEL))
        # Offline fixture: no gateway catalog call; use the provisioned table.
        self.runtime.database.graphs.live_model_routes = None
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
            db.add(user)
            await db.flush()
            cookie, csrf = self.runtime.security.issue_session(user.id, user.auth_version)
            db.add(Session(id="session", owner_id="actor", model=CHAT_MODEL,
                           visibility="private", surface="web", status="running"))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, run_dispatcher=False)),
            base_url="http://test", cookies={COOKIE: cookie},
            headers={"x-taskonaut-csrf": csrf},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def publish(self, definition):
        async with self.runtime.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await self.runtime.database.graphs.save(definition, 0, actor, transaction=db)
            return await self.runtime.database.graphs.publish(
                definition.id, draft.version, actor, transaction=db,
            )

    async def test_member_participation_after_sharing_preserves_authorship(self):
        graph_ref = (await self.publish(graph(entries()))).graph.model_dump(mode="json")
        path = "/api/sessions/session"
        selected = await self.client.put(path + "/agent-graph", json={"graph": graph_ref})
        self.assertEqual(selected.status_code, 200, selected.text)
        changed = await self.client.put(path + "/visibility", json={
            "expected_visibility": "private", "expected_pending_visibility": None, "visibility": "shared",
        })
        self.assertEqual(changed.status_code, 200, changed.text)
        async with self.runtime.database.sessions.begin() as db:
            db.add(User(id="member", username="member", display_name="Team member", password="unused"))
        member, csrf = self.runtime.security.issue_session("member", 1)
        self.client.cookies[COOKIE] = member
        self.client.headers["x-taskonaut-csrf"] = csrf
        detail = await self.client.get(path)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertFalse(detail.json()["session"]["can_change_visibility"])
        submitted = await self.client.post(path + "/messages", json={
            "request_key": "member-entry", "prompt": "Please check this", "expected_visibility": "shared",
        })
        self.assertEqual(submitted.status_code, 202, submitted.text)
        self.assertEqual(submitted.json()["actor_id"], "member")
        owner, owner_csrf = self.runtime.security.issue_session("actor", 1)
        self.client.cookies[COOKIE] = owner
        self.client.headers["x-taskonaut-csrf"] = owner_csrf
        messages = await self.client.get(path + "/messages")
        self.assertEqual(messages.status_code, 200, messages.text)
        message, = messages.json()
        self.assertEqual(message["author_name"], "Team member")
        self.assertFalse(message["is_self"])
        revoke = await self.client.put(path + "/visibility", json={
            "expected_visibility": "shared", "expected_pending_visibility": None, "visibility": "private",
        })
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.client.cookies[COOKIE] = member
        self.client.headers["x-taskonaut-csrf"] = csrf
        refused = await self.client.post(path + "/messages", json={
            "request_key": "extend-access", "prompt": "More work", "expected_visibility": "shared",
        })
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(len((await self.client.get(path + "/messages")).json()), 1)

    def hide_model(self, alias):
        settings = self.runtime.settings
        settings.model_routes = [
            route.model_copy(update={"selectable": False}) if route.alias == alias else route
            for route in settings.model_routes
        ]
        settings.provision_models((CHAT_MODEL, API_MODEL, CRON_MODEL, SUPPORT_MODEL))

    async def test_session_remains_readable_with_invalid_sealed_goal_fields(self):
        async with self.runtime.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="actor", auth_version=0,
                objective=self.runtime.security.seal("Visible objective"), status="blocked",
                generation=3, model=CHAT_MODEL, grants_key="fixture",
                reason="invalid", acceptance_summary="invalid",
            ))
        response = await self.client.get("/api/sessions/session")
        self.assertEqual(response.status_code, 200, response.text)
        goal = response.json()["goal"]
        self.assertEqual(goal["objective"], "Visible objective")
        self.assertEqual(goal["status"], "blocked")
        self.assertEqual(goal["generation"], 3)
        self.assertEqual(goal["reason"], "")
        self.assertNotIn("acceptance", goal)
        async with self.runtime.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.objective = "invalid"
        response = await self.client.get("/api/sessions/session")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["goal"]["objective"], "")
        self.assertEqual(response.json()["goal"]["status"], "blocked")

    async def test_user_cannot_select_or_admit_internal_graph(self):
        definition = graph(entries()).model_copy(update={"id": "internal", "internal": True})
        await self.publish(definition)
        reference = {"id": "internal", "revision": 1}
        selection = await self.client.put(
            "/api/sessions/session/agent-graph", json={"graph": reference},
        )
        self.assertEqual(selection.status_code, 422, selection.text)
        submission = await self.client.post(
            "/api/sessions/session/messages",
            json={"prompt": "Run this", "request_key": "internal-test", "graph": reference},
        )
        self.assertEqual(submission.status_code, 422, submission.text)

    async def test_entry_override_to_reserve_removes_only_the_redundant_attempt(self):
        definition = same_node_graph()
        entry, successor = definition.nodes
        definition = definition.model_copy(update={
            "nodes": (entry.model_copy(update={"fallback_model": SUPPORT_MODEL}), successor),
        })
        publication = await self.publish(definition)
        database = self.runtime.database
        async with database.sessions() as db:
            actor = await db.get(User, "actor")
            for primary, reserve in ((SUPPORT_MODEL, None), (API_MODEL, SUPPORT_MODEL)):
                with self.subTest(primary=primary):
                    _, manifest, target = await database.graphs.resolve(
                        db, actor, None, publication.graph, ModelSelection(model=primary),
                    )
                    self.assertEqual(manifest.node(target).selection.model, primary)
                    self.assertEqual(manifest.node(target).fallback_model, reserve)
                    self.assertEqual(manifest.node(successor.id).selection.model, CHAT_MODEL)
        self.assertEqual(publication.definition.node(entry.id).fallback_model, SUPPORT_MODEL)

    async def test_hidden_model_refuses_new_overrides_and_keeps_saved_one(self):
        publication = await self.publish(same_node_graph())
        reference = publication.graph.model_dump(mode="json")
        selection = {"model": SUPPORT_MODEL, "effort": None}
        override = {"graph": reference, "selection": selection}
        saved = await self.client.put("/api/sessions/session/agent-graph", json=override)
        self.assertEqual(saved.status_code, 200, saved.text)

        self.hide_model(SUPPORT_MODEL)
        database = self.runtime.database
        async with database.sessions() as db:
            actor = await db.get(User, "actor")
            model_choice = ModelSelection.model_validate(selection)
            with self.assertRaises(HTTPException) as copied:
                await database.graphs.resolve(
                    db, actor, "session", publication.graph, model_choice, selection_source="new",
                )
            self.assertEqual(copied.exception.status_code, 422)
            _, manifest, entry = await database.graphs.resolve(
                db, actor, None, publication.graph, model_choice, selection_source="retained",
            )
            self.assertEqual(manifest.node(entry).selection, model_choice)

        refused = await self.client.post("/api/sessions", json={"model": SUPPORT_MODEL})
        self.assertEqual(refused.status_code, 422, refused.text)
        new = await self.client.post("/api/sessions", json={})
        self.assertEqual(new.status_code, 200, new.text)
        new_root = "/api/sessions/" + new.json()["id"]
        response = await self.client.put(new_root + "/agent-graph", json=override)
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.post(new_root + "/messages", json={
            **override, "prompt": "Run with a new override", "request_key": "new-override",
        })
        self.assertEqual(response.status_code, 422, response.text)

        current = await self.client.get("/api/sessions/session/agent-graph")
        self.assertEqual(current.json()["selection"], selection)
        response = await self.client.post("/api/sessions/session/messages", json={
            **override, "prompt": "Use the saved override", "request_key": "saved-override",
        })
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["model"], SUPPORT_MODEL)

        preview = await self.client.get(
            "/api/agent-graphs/same-node/revisions/1/connections?session_id=session",
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        response = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Continue the admitted chat", "request_key": "existing-instance",
        })
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["model"], SUPPORT_MODEL)

    async def test_swarm_can_inherit_but_not_explicitly_choose_a_hidden_model(self):
        process = AgentGraphDefinition(
            id="swarm-entry", name="Swarm entry", entry_node_id="read",
            nodes=(node("read", "Read", SUPPORT_MODEL),),
            edges=(AgentEdge(id="end", source_node_id="read", on_outcome="done", target_node_id=None),),
        )
        reference = (await self.publish(process)).graph
        self.hide_model(SUPPORT_MODEL)
        launch = {"graph": reference.model_dump(mode="json"), "prompt": "Run with the published model", "workers": 2}
        rejected = await self.client.post("/api/swarms", json={
            **launch, "request_key": "new-worker-choice", "worker_models": [SUPPORT_MODEL],
        })
        self.assertEqual(rejected.status_code, 422, rejected.text)
        accepted = await self.client.post("/api/swarms", json={**launch, "request_key": "inherit-worker"})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        async with self.runtime.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(Turn.model))), [SUPPORT_MODEL] * 3)

    async def test_new_api_run_cannot_reuse_a_hidden_chat_override(self):
        publication = await self.publish(same_node_graph().model_copy(update={"entries": ()}))
        choice = {"graph": publication.graph.model_dump(mode="json"), "selection": {"model": SUPPORT_MODEL}}
        saved = await self.client.put("/api/sessions/session/agent-graph", json=choice)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.hide_model(SUPPORT_MODEL)

        rejected = await self.client.post("/api/product/runs", json={
            **choice, "session_id": "session", "request_key": "api-new-override", "prompt": "Run the API entry",
        })
        self.assertEqual(rejected.status_code, 422, rejected.text)
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 0)

    async def first_visit(self, turn_id):
        async with self.runtime.database.sessions() as db:
            run = await db.get(AgentGraphRun, turn_id)
            visits = list((await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == turn_id,
            ).order_by(AgentGraphVisit.ordinal))).all())
            admission = await db.get(AgentGraphAdmission, turn_id)
            turn = await db.get(Turn, turn_id)
            binding, _ = await self.runtime.database.graphs.binding(db, turn_id)
        return run, visits, admission, turn, binding

    async def test_api_and_dialog_handlers_record_their_own_first_visit(self):
        publication = await self.publish(graph(entries()))
        async with self.runtime.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Turn))

        response = await self.client.post("/api/product/runs", json={
            "session_id": "session", "request_key": "api-call", "prompt": "Run the API entry",
            "graph": publication.graph.model_dump(mode="json"),
        })
        self.assertEqual(response.status_code, 202, response.text)
        api_turn = response.json()["turn_id"]
        run, visits, admission, turn, binding = await self.first_visit(api_turn)
        self.assertEqual(run.node_id, "api_step")
        self.assertEqual([visit.node_id for visit in visits], ["api_step"])
        self.assertEqual(turn.model, API_MODEL)
        self.assertEqual(json.loads(admission.manifest)["entry_node_id"], "first")
        assert binding.selection is not None
        self.assertEqual(binding.selection.model, API_MODEL)
        async with self.runtime.database.sessions() as db:
            receipt = await self.runtime.database.graphs.launch(db, api_turn)
            revision = await db.get(AgentGraphPublication, "ingress")
        self.assertEqual(receipt.entry_node_id, "api_step")
        self.assertEqual(revision.definition, publication.definition.model_dump_json())

        dialog = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Run the dialog entry", "request_key": "dialog-call",
            "graph": publication.graph.model_dump(mode="json"),
        })
        self.assertEqual(dialog.status_code, 202, dialog.text)
        run, visits, admission, turn, binding = await self.first_visit(dialog.json()["id"])
        self.assertEqual(run.node_id, "first")
        self.assertEqual([visit.node_id for visit in visits], ["first"])
        self.assertEqual(turn.model, CHAT_MODEL)
        self.assertEqual(json.loads(admission.manifest)["entry_node_id"], "first")
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), before + 2)

    async def test_queued_edits_require_the_visible_original(self):
        publication = await self.publish(graph(entries()))
        graph_ref = publication.graph.model_dump(mode="json")
        first = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Running", "request_key": "running", "graph": graph_ref,
        })
        self.assertEqual(first.status_code, 202, first.text)
        async with self.runtime.database.sessions.begin() as db:
            (await db.get(Turn, first.json()["id"])).status = "running"
            session = await db.get(Session, "session")
            session.active_turn, session.status = first.json()["id"], "running"
        queued = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Original", "request_key": "queued-edit", "graph": graph_ref,
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        turn_id = queued.json()["id"]
        async with self.runtime.database.sessions.begin() as db:
            turn = await db.get(Turn, turn_id)
            turn.prompt = self.runtime.security.seal("Original\n\nPrivate context")
        path = f"/api/turns/{turn_id}"
        missing = await self.client.patch(path, json={"prompt": "Missing original"})
        self.assertEqual(missing.status_code, 422)
        results = await asyncio.gather(*[
            self.client.patch(path, json={"prompt": text, "expected_prompt": "Original"})
            for text in ("First", "Second")
        ])
        self.assertEqual(sorted(result.status_code for result in results), [200, 409])
        messages = await self.client.get("/api/sessions/session/messages")
        self.assertEqual(messages.status_code, 200, messages.text)
        saved = next(message["content"] for message in messages.json() if message["turn_id"] == turn_id)
        self.assertIn(saved, ("First", "Second"))
        stale = await self.client.patch(path, json={"prompt": "Stale", "expected_prompt": "Original"})
        self.assertEqual(stale.status_code, 409)
        self.assertNotIn(saved, stale.text)
        from taskonaut.settings_models import SettingSkill
        async with self.runtime.database.sessions.begin() as db:
            db.add(SettingSkill(owner_id="actor", scope_key="actor", name="example", description="Example",
                                content=self.runtime.security.seal("Instructions")))
        expanded = await self.client.patch(path, json={"prompt": "/example ".ljust(500_000, "a"), "expected_prompt": saved})
        self.assertEqual(expanded.status_code, 200)
        messages = await self.client.get("/api/sessions/session/messages")
        original = next(message["content"] for message in messages.json() if message["turn_id"] == turn_id)
        self.assertGreater(len(original), 500_000)
        changed = await self.client.patch(path, json={"prompt": "Final", "expected_prompt": original})
        self.assertEqual(changed.status_code, 200, changed.text)
        async with self.runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            self.assertEqual(self.runtime.security.unseal(turn.prompt).decode(), "Final\n\nPrivate context")

    async def test_cancel_before_claim_settles_only_its_own_graph(self):
        publication = await self.publish(graph(entries()))
        graph_ref = publication.graph.model_dump(mode="json")
        first = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Synthetic timer", "request_key": "timer", "graph": graph_ref,
        })
        self.assertEqual(first.status_code, 202, first.text)
        first_id = first.json()["id"]
        # The first synthetic timer is executing; the next input must queue.
        async with self.runtime.database.sessions.begin() as db:
            (await db.get(Turn, first_id)).status = "running"
            session = await db.get(Session, "session")
            session.active_turn, session.status = first_id, "running"

        queued_body = {"prompt": "Queued follow-up", "request_key": "queued", "graph": graph_ref}
        second = await self.client.post("/api/sessions/session/messages", json=queued_body)
        self.assertEqual(second.status_code, 202, second.text)
        second_id = second.json()["id"]
        self.assertEqual(second.json()["status"], "queued")

        replay = await self.client.post("/api/sessions/session/messages", json=queued_body)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["id"], second_id)
        async with self.runtime.database.sessions() as db:
            self.assertEqual((await db.get(Turn, second_id)).status, "queued")
            self.assertEqual((await db.get(AgentGraphRun, second_id)).state, "active")
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 2)

        cancelled = await self.client.delete(f"/api/turns/{second_id}")
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertTrue(cancelled.json()["cancelled"])
        async with self.runtime.database.sessions() as db:
            self.assertEqual((await db.get(Turn, second_id)).status, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, second_id)).state, "stopped")
            self.assertIsNotNone(await db.get(AgentGraphAdmission, second_id))
            self.assertEqual((await db.get(AgentGraphRun, first_id)).state, "active")
            self.assertEqual((await db.get(Turn, first_id)).status, "running")

        # A repeated request key still returns the cancelled message; it never
        # re-admits or resurrects the graph run.
        replay = await self.client.post("/api/sessions/session/messages", json=queued_body)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["id"], second_id)
        async with self.runtime.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, second_id)).state, "stopped")

        # Acknowledging the first Stop and archiving then allows retirement.
        async with self.runtime.database.sessions() as db:
            actor = await db.get(User, "actor")
        await self.runtime.database.stop(actor, "session")
        await self.runtime.database.stopped(first_id)
        archived = await self.client.patch("/api/sessions/session", json={"archived": True})
        self.assertEqual(archived.status_code, 200, archived.text)
        retired = await self.client.post(
            f"/api/settings/agent-graphs/{publication.graph.id}/retire",
        )
        self.assertEqual(retired.status_code, 204, retired.text)
        async with self.runtime.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, first_id)).state, "stopped")

    async def test_only_the_admitting_entry_can_return_a_previous_turn(self):
        publication = await self.publish(graph(entries()))
        graph_ref = publication.graph.model_dump(mode="json")
        for first in ("chat", "api"):
            with self.subTest(first=first):
                key = f"receipt-{first}"
                api = ("/api/product/runs", {
                    "session_id": "session", "request_key": key, "prompt": "Run", "graph": graph_ref,
                })
                chat = ("/api/sessions/session/messages", {
                    "request_key": f"api:{key}", "prompt": "Run", "graph": graph_ref,
                })
                (path, body), (other_path, other_body) = (chat, api) if first == "chat" else (api, chat)
                field = "id" if first == "chat" else "turn_id"
                accepted = await self.client.post(path, json=body)
                self.assertEqual(accepted.status_code, 202, accepted.text)
                refused = await self.client.post(other_path, json=other_body)
                self.assertEqual(refused.status_code, 409, refused.text)
                repeat = await self.client.post(path, json=body)
                self.assertEqual(repeat.status_code, 202, repeat.text)
                self.assertEqual(repeat.json()[field], accepted.json()[field])
                _, visits, _, _, _ = await self.first_visit(accepted.json()[field])
                self.assertEqual([v.node_id for v in visits], ["first" if first == "chat" else "api_step"])
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 2)

    async def test_interactive_parameter_narrows_retained_question_authority(self):
        from taskonaut.agent import DurableQuestions
        from taskonaut.agent_graph_contracts import BuiltinToolRef, GraphAuthorityPolicy, GraphParameter
        from taskonaut.agent_graph_instance import admitted_parameters
        from taskonaut.agent_graph_models import AgentGraphAuthority

        base = same_node_graph()
        entry = base.nodes[0].model_copy(update={"tools": (BuiltinToolRef(name="ask_user_question"),)})
        process = base.model_copy(update={
            "nodes": (entry, base.nodes[1]),
            "parameters": (GraphParameter(key="interactive", label="Ask questions", type="boolean", default=True),),
        })
        database = self.runtime.database
        database.graphs.native_toolsets = (DurableQuestions(answerer=None, id="ask_user").get_toolset(),)
        ref = (await self.publish(process)).graph.model_dump(mode="json")
        requests = (
            ("/api/sessions/session/messages", {"prompt": "Describe the change"}, True, "id"),
            ("/api/product/runs", {
                "session_id": "session", "prompt": "Describe the change", "parameters": {"interactive": False},
            }, False, "turn_id"),
        )
        for path, body, interactive, response_id in requests:
            response = await self.client.post(path, json={**body, "graph": ref, "request_key": f"ask-mode-{interactive}"})
            self.assertEqual(response.status_code, 202, response.text)
            turn_id = response.json()[response_id]
            async with database.sessions() as db:
                root = await db.get(AgentGraphAuthority, database.graphs.root_authority_identity(turn_id))
                policy = GraphAuthorityPolicy.model_validate_json(root.policy)
                self.assertEqual(await admitted_parameters(database, db, turn_id), {"interactive": interactive})
                self.assertEqual("ask_user_question" in policy.tools, interactive)
                self.assertEqual(policy.models, (CHAT_MODEL,))

    async def test_first_successful_chat_admission_owns_revision_and_parameters(self):
        from taskonaut.agent_graph_contracts import GraphParameter, InputBinding
        from taskonaut.agent_graph_instance import admitted_parameters

        base = same_node_graph()
        process = base.model_copy(update={"nodes": (
            base.nodes[0].model_copy(update={"inputs": {"project": InputBinding(key="project")}}), base.nodes[1],
        ), "parameters": (
            GraphParameter(key="project", label="Project", type="string", required=True),
            GraphParameter(key="limit", label="Limit", type="integer", default=0),
            GraphParameter(key="verbose", label="Detailed", type="boolean", default=False),
        )})
        ref = (await self.publish(process)).graph.model_dump(mode="json")
        other = (await self.publish(graph(entries()))).graph.model_dump(mode="json")
        config, messages = "/api/sessions/session/agent-graph", "/api/sessions/session/messages"
        request = {"graph": ref, "prompt": "Describe the change", "request_key": "launch"}
        invalid = await self.client.post(messages, json=request)
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertFalse((await self.client.get(config)).json()["instance"])
        request["parameters"] = {"project": "reports", "limit": 0}
        accepted = await self.client.post(messages, json=request)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        first = accepted.json()["id"]
        replay = await self.client.post(messages, json={**request, "parameters": {"limit": 0, "project": "reports"}})
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["id"], first)
        conflict = await self.client.post(messages, json={**request, "parameters": {"project": "other"}})
        self.assertEqual(conflict.status_code, 409)

        default = await self.client.put("/api/agent-graphs/default", json=other)
        self.assertEqual(default.status_code, 200, default.text)
        expected = {"project": "reports", "limit": 0, "verbose": False}
        response = await self.client.get(config)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "graph": ref, "latest": False, "selection": None, "instance": True, "parameters": expected, "youtrack_issue": None,
            "process_withdrawn": False,
            "pinned_graph": {
                "graph": ref, "name": "Same node", "allow_entry_override": True,
                "entry": {"id": "first", "label": "01", "kind": "agent",
                          "selection": {"model": CHAT_MODEL, "effort": None}},
            },
        })
        changed = await self.client.put(config, json={"graph": other})
        self.assertEqual(changed.status_code, 409, changed.text)
        for invalid in ({"graph": other}, {"parameters": {"project": "different"}}, {"connections": ["unrelated"]}):
            rejected = await self.client.post(messages, json={"prompt": "Again", "request_key": "again", **invalid})
            self.assertIn(rejected.status_code, (409, 422), rejected.text)
        next_turn = await self.client.post(messages, json={"prompt": "Continue", "request_key": "again"})
        self.assertEqual(next_turn.status_code, 202, next_turn.text)
        database = self.runtime.database
        async with database.sessions() as db:
            for tid in (first, next_turn.json()["id"]):
                admitted = await db.get(AgentGraphAdmission, tid)
                self.assertEqual((admitted.graph_id, admitted.revision), (ref["id"], ref["revision"]))
                self.assertEqual(await admitted_parameters(database, db, tid), expected)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 2)

        external = await self.client.post("/api/product/runs", json={
            "session_id": "session", "request_key": "external", "prompt": "Run separately", "graph": ref,
            "parameters": {"project": "automation"},
        })
        self.assertEqual(external.status_code, 202, external.text)
        api_turn = external.json()["turn_id"]
        async with database.sessions() as db:
            self.assertEqual((await admitted_parameters(database, db, api_turn))["project"], "automation")
            self.assertFalse(await database.graphs.compatible_steering(db, first, api_turn))
        self.assertEqual((await self.client.get(config)).json()["parameters"], expected)

    async def test_folder_default_resolves_from_persisted_folder_at_first_private_admission(self):
        from taskonaut.agent_graph_contracts import GraphParameter, InputBinding
        from taskonaut.agent_graph_instance import admitted_parameters

        base = same_node_graph()
        process = base.model_copy(update={"nodes": (
            base.nodes[0].model_copy(update={"inputs": {"project": InputBinding(key="project")}}), base.nodes[1],
        ), "parameters": (
            GraphParameter(key="project", label="Project", type="string", required=True,
                           choices=("0-15", "0-16"), folder_defaults={"Reports": "0-15", "Finance": "0-16"}),
        )})
        ref = (await self.publish(process)).graph.model_dump(mode="json")
        database = self.runtime.database

        async def add_session(session_id: str, visibility: str = "private") -> None:
            async with database.sessions.begin() as db:
                db.add(Session(id=session_id, owner_id="actor", model=CHAT_MODEL,
                               visibility=visibility, surface="web", status="running"))

        async def set_folder(session_id: str, folder: str) -> None:
            async with database.sessions.begin() as db:
                pref = await db.get(SessionPreference, ("actor", session_id))
                if pref is None:
                    pref = SessionPreference(user_id="actor", session_id=session_id, folder=folder)
                    db.add(pref)
                else:
                    pref.folder = folder

        async def launch(session_id: str, request_key: str, parameters=None):
            return await self.client.post(
                f"/api/sessions/{session_id}/messages",
                json={"graph": ref, "prompt": "Describe the change", "request_key": request_key,
                      **({"parameters": parameters} if parameters is not None else {})},
            )

        await set_folder("session", "Reports")
        accepted = await launch("session", "folder-launch")
        self.assertEqual(accepted.status_code, 202, accepted.text)
        first = accepted.json()["id"]
        async with database.sessions() as db:
            self.assertEqual(await admitted_parameters(database, db, first), {"project": "0-15"})

        await add_session("explicit")
        await set_folder("explicit", "Reports")
        explicit = await launch("explicit", "folder-explicit", {"project": "0-16"})
        self.assertEqual(explicit.status_code, 202, explicit.text)
        explicit_turn = explicit.json()["id"]
        async with database.sessions() as db:
            self.assertEqual(await admitted_parameters(database, db, explicit_turn), {"project": "0-16"})

        await set_folder("session", "Finance")
        moved = await launch("session", "folder-moved")
        self.assertEqual(moved.status_code, 202, moved.text)
        moved_turn = moved.json()["id"]
        async with database.sessions() as db:
            self.assertEqual(await admitted_parameters(database, db, moved_turn), {"project": "0-15"})

        await add_session("miss")
        await set_folder("miss", "reports")
        missed = await launch("miss", "folder-miss")
        self.assertEqual(missed.status_code, 422, missed.text)

        await add_session("shared-chat", "shared")
        await set_folder("shared-chat", "Reports")
        shared = await launch("shared-chat", "folder-shared")
        self.assertEqual(shared.status_code, 422, shared.text)

    async def test_hidden_graph_cannot_be_chosen_for_a_new_chat_but_the_saved_pin_still_runs(self):
        publication = await self.publish(same_node_graph())
        chosen = publication.graph.model_dump(mode="json")
        saved = "/api/sessions/session"
        selected = await self.client.put(f"{saved}/agent-graph", json={"graph": chosen})
        self.assertEqual(selected.status_code, 200, selected.text)
        database = self.runtime.database
        async with database.sessions.begin() as db:
            db.add(Session(id="fresh", owner_id="actor", model=CHAT_MODEL, visibility="private", surface="web"))
        catalog = await self.client.put(f"/api/settings/agent-graphs/{publication.graph.id}/catalog", json={
            "revision": publication.graph.revision, "listed": False,
        })
        self.assertEqual(catalog.status_code, 204, catalog.text)
        fresh = "/api/sessions/fresh"
        refused = await self.client.put(f"{fresh}/agent-graph", json={"graph": chosen})
        self.assertEqual(refused.status_code, 422, refused.text)
        launch = {"graph": chosen, "prompt": "Describe the change", "request_key": "launch-hidden"}
        refused = await self.client.post(f"{fresh}/messages", json=launch)
        self.assertEqual(refused.status_code, 422, refused.text)
        configuration = await self.client.get(f"{fresh}/agent-graph")
        self.assertIsNone(configuration.json()["pinned_graph"])
        accepted = await self.client.post(f"{saved}/messages", json=launch)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        configuration = await self.client.get(f"{saved}/agent-graph")
        self.assertEqual(configuration.json()["pinned_graph"]["graph"], chosen)
        async with database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)

    async def test_new_chat_cannot_choose_a_retained_old_revision_of_a_listed_process(self):
        publication = await self.publish(same_node_graph())
        chosen = publication.graph.model_dump(mode="json")
        saved = "/api/sessions/session"
        selected = await self.client.put(f"{saved}/agent-graph", json={"graph": chosen})
        self.assertEqual(selected.status_code, 200, selected.text)
        database = self.runtime.database
        async with database.sessions.begin() as db:
            db.add(Session(id="fresh", owner_id="actor", model=CHAT_MODEL, visibility="private", surface="web"))
        path = f"/api/settings/agent-graphs/{publication.graph.id}"
        draft = await self.client.get(path)
        published = await self.client.post(f"{path}/publish", json={"expected_version": draft.json()["version"]})
        self.assertEqual(published.status_code, 200, published.text)
        latest = published.json()["graph"]
        self.assertGreater(latest["revision"], chosen["revision"])
        self.assertEqual([x["graph"] for x in (await self.client.get("/api/agent-graphs")).json()], [latest])
        request = {"graph": chosen, "prompt": "Describe the change", "request_key": "launch"}
        fresh = "/api/sessions/fresh"
        refused = await self.client.post(f"{fresh}/messages", json=request)
        self.assertEqual(refused.status_code, 422, refused.text)
        configuration = await self.client.get(f"{fresh}/agent-graph")
        self.assertIsNone(configuration.json()["pinned_graph"])
        accepted = await self.client.post(f"{fresh}/messages", json={**request, "graph": latest})
        self.assertEqual(accepted.status_code, 202, accepted.text)
        accepted = await self.client.post(f"{saved}/messages", json=request)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        configuration = await self.client.get(f"{saved}/agent-graph")
        self.assertEqual(configuration.json()["pinned_graph"]["graph"], chosen)

    async def test_withdrawn_chat_preserves_history_without_replacing_process(self):
        publication = await self.publish(same_node_graph())
        chosen = publication.graph.model_dump(mode="json")
        path = f"/api/settings/agent-graphs/{publication.graph.id}"
        chat = "/api/sessions/session"
        request = {"graph": chosen, "prompt": "Describe the change", "request_key": "launch"}
        first = await self.client.post(f"{chat}/messages", json=request)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertFalse((await self.client.get(f"{chat}/agent-graph")).json()["process_withdrawn"])
        draft = (await self.client.get(path)).json()
        result = await self.client.post(f"{path}/unpublish", json={"expected_version": draft["version"]})
        self.assertEqual(result.status_code, 200, result.text)
        config = (await self.client.get(f"{chat}/agent-graph")).json()
        self.assertTrue(config["instance"] and config["process_withdrawn"])
        self.assertEqual(config["graph"], chosen)
        self.assertIsNone(config["pinned_graph"])
        refused = await self.client.post(f"{chat}/messages", json={**request, "request_key": "again"})
        self.assertEqual(refused.status_code, 422, refused.text)
        self.assertEqual(len((await self.client.get(f"{chat}/messages")).json()), 1)

    async def test_unpinned_history_is_readable_but_not_a_new_api_or_swarm_choice(self):
        publication = await self.publish(same_node_graph())
        path = f"/api/settings/agent-graphs/{publication.graph.id}"
        draft = (await self.client.get(path)).json()
        published = await self.client.post(f"{path}/publish", json={"expected_version": draft["version"]})
        self.assertEqual(published.status_code, 200, published.text)
        old = publication.graph.model_dump(mode="json")
        self.assertEqual((await self.client.get(f"{path}/revisions/{old['revision']}")).status_code, 200)
        self.assertEqual((await self.client.get(f"{path}/revisions?before=9223372036854775808")).status_code, 422)
        for endpoint, body in (
            ("/api/product/runs", {"session_id": "session"}),
            ("/api/swarms", {"workers": 2, "visibility": "private", "budget_seconds": 60}),
        ):
            response = await self.client.post(endpoint, json={
                **body, "graph": old, "prompt": "Describe the change", "request_key": "old",
            })
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("current listed revision", response.text)

    async def test_first_chat_can_inherit_the_fixed_workspace_revision_after_republication(self):
        publication = await self.publish(same_node_graph())
        saved = publication.graph.model_dump(mode="json")
        default = await self.client.put("/api/agent-graphs/default", json=saved)
        self.assertEqual(default.status_code, 200, default.text)
        path = f"/api/settings/agent-graphs/{publication.graph.id}"
        draft = await self.client.get(path)
        published = await self.client.post(f"{path}/publish", json={"expected_version": draft.json()["version"]})
        self.assertEqual(published.status_code, 200, published.text)
        self.assertNotEqual(published.json()["graph"], saved)
        path = "/api/sessions/session"
        accepted = await self.client.post(f"{path}/messages", json={"prompt": "Continue", "request_key": "fixed-default"})
        self.assertEqual(accepted.status_code, 202, accepted.text)
        configuration = await self.client.get(f"{path}/agent-graph")
        self.assertEqual(configuration.json()["pinned_graph"]["graph"], saved)

    async def test_external_starts_ignore_chat_only_values_and_check_their_own_defaults(self):
        from fastapi import HTTPException

        from taskonaut.agent_graph_contracts import GraphParameter, InputBinding
        from taskonaut.agent_graph_instance import admitted_parameters
        from taskonaut.contracts import NewMessage

        database = self.runtime.database
        base = graph(entries())
        process = base.model_copy(update={
            "parameters": (
                GraphParameter(key="ticket", label="Ticket", type="string", required=True),
                GraphParameter(key="count", label="Count", type="integer", default=0),
            ),
            "nodes": tuple(n.model_copy(update={"inputs": {
                "value": InputBinding(key="ticket" if n.id == "first" else "count"),
            }}) for n in base.nodes),
        })
        ref = (await self.publish(process)).graph
        chat = {"prompt": "Run the dialog", "request_key": "require-ticket", "graph": ref.model_dump(mode="json")}
        self.assertEqual((await self.client.post("/api/sessions/session/messages", json=chat)).status_code, 422)
        accepted = await self.client.post("/api/sessions/session/messages", json={**chat, "parameters": {"ticket": "UI-3", "count": 9}})
        self.assertEqual(accepted.status_code, 202, accepted.text)
        api = {"prompt": "Run separately", "request_key": "bound-inputs", "graph": chat["graph"], "session_id": "session"}
        invalid = await self.client.post("/api/product/runs", json={**api, "parameters": {"ticket": "UI-4"}})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        accepted_api = await self.client.post("/api/product/runs", json=api)
        self.assertEqual(accepted_api.status_code, 202, accepted_api.text)
        async with database.sessions() as db:
            actor = await db.get(User, "actor")
            self.assertEqual(await admitted_parameters(database, db, accepted_api.json()["turn_id"]), {"count": 0})

        for source, target, context in (
            ("schedule", "cron_step", {"entry_schedule": TIMING}),
            ("event", "support", {"entry_event": EVENT, "entry_connections": (SUPPORT,)}),
        ):
            async with database.sessions() as db:
                await database.graphs.resolve(db, actor, "session", ref, None, entry_source=source, **context, verify_trigger_inputs=True)
            turn = await database.submit(actor, "session", NewMessage(
                graph=ref, prompt="Run a trigger", request_key=f"{source}-inputs",
            ), entry_source=source, **context)
            async with database.sessions() as db:
                self.assertEqual((await db.get(AgentGraphRun, turn.id)).node_id, target)
                self.assertEqual(await admitted_parameters(database, db, turn.id), {"count": 0})

        needs_value = process.model_copy(update={"id": "missing-default", "parameters": (
            process.parameters[0], GraphParameter(key="count", label="Count", type="integer", required=True),
        )})
        ref = (await self.publish(needs_value)).graph
        async with database.sessions() as db:
            with self.assertRaisesRegex(HTTPException, "Required launch parameter 'count'") as failure:
                await database.graphs.resolve(
                    db, actor, "session", ref, None, entry_source="schedule", entry_schedule=TIMING, verify_trigger_inputs=True,
                )
            self.assertEqual(failure.exception.status_code, 422)

    async def test_external_contract_parameter_requires_a_reachable_terminal(self):
        from taskonaut.agent_graph_contracts import GraphParameter, ResultContract
        from taskonaut.agent_graph_instance import admitted_parameters

        process = graph(entries()).model_copy(update={
            "parameters": (GraphParameter(key="expected_digest", label="Digest", type="string", required=True),),
            "result_contract": ResultContract.model_validate({
                "version": 1,
                "terminal_edges": ["api-done"],
                "inputs": [{"name": "expected_digest", "type": "string"}],
                "predicate": "inputs['expected_digest'] != ''",
                "evidence": [{"kind": "revision"}],
            }),
        })
        ref = (await self.publish(process)).graph
        api = {"prompt": "Audit the receipt", "graph": ref.model_dump(mode="json"), "session_id": "session"}
        parameters = {"expected_digest": "sha256:" + "a" * 64}
        response = await self.client.post("/api/product/runs", json={
            **api, "request_key": "contract-input", "parameters": parameters,
        })
        self.assertEqual(response.status_code, 202, response.text)

        for key, invalid in (("missing-contract-input", {}), ("invalid-contract-input", {"expected_digest": 1})):
            with self.subTest(key=key):
                refused = await self.client.post("/api/product/runs", json={
                    **api, "request_key": key, "parameters": invalid,
                })
                self.assertEqual(refused.status_code, 422, refused.text)

        database = self.runtime.database
        async with database.sessions() as db:
            turn_id = response.json()["turn_id"]
            self.assertEqual(await admitted_parameters(database, db, turn_id), parameters)
            self.assertEqual((await db.get(AgentGraphRun, turn_id)).node_id, "api_step")
            actor = await db.get(User, "actor")
            context = {"entry_source": "schedule", "entry_schedule": TIMING, "verify_trigger_inputs": True}
            _, _, target = await database.graphs.resolve(db, actor, "session", ref, None, **context)
            self.assertEqual(target, "cron_step")
            with self.assertRaisesRegex(HTTPException, "Unknown launch parameter: 'expected_digest'") as failure:
                await database.graphs.resolve(db, actor, "session", ref, None, parameters=parameters, **context)
            self.assertEqual(failure.exception.status_code, 422)

    async def test_pinned_issue_preview_and_next_message_agree_after_revocation(self):
        from test_graph_process_connections import ISSUE_POLICY, FakeProductConnections, grant, row

        from taskonaut.agent_graph_contracts import ConnectorToolRef

        account = "issue-read"
        adapter = FakeProductConnections(
            [row(account, "Issue desk", "youtrack", ISSUE_POLICY)], {account: grant(account, "youtrack", ISSUE_POLICY)},
        )
        self.runtime.database.product_connections = adapter
        base = same_node_graph()
        process = base.model_copy(update={"require_youtrack_issue": True, "nodes": (
            base.nodes[0].model_copy(update={"tools": (ConnectorToolRef(
                operation="youtrack_issue_read", grant_id=account, required=False,
            ),)}), base.nodes[1],
        )})
        ref = (await self.publish(process)).graph
        messages = "/api/sessions/session/messages"
        view = f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections"
        start = await self.client.post(messages, json={
            "prompt": "Read one issue", "request_key": "issue-start", "graph": ref.model_dump(mode="json"),
            "youtrack_issue": {"grant_id": account, "issue_id": "UI-3"},
        })
        self.assertEqual(start.status_code, 202, start.text)
        before = await self.client.get(view, params={"session_id": "session"})
        self.assertEqual([item["id"] for item in before.json()["connections"]], [account])
        adapter.rows.clear()
        adapter.grants.clear()
        after = await self.client.get(view, params={"session_id": "session"})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual((after.json()["connections"], after.json()["missing_required"]), ([], 1))
        refused = await self.client.post(messages, json={"prompt": "Continue", "request_key": "issue-again"})
        self.assertIn(refused.status_code, (403, 409), refused.text)
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)

    async def test_changed_child_cannot_add_a_required_account_to_an_existing_chat(self):
        from test_subworkflows import root_graph, subworkflow_node

        from taskonaut.agent_graph_contracts import DeterministicNode, SubworkflowTerminalMap
        from taskonaut.agent_graph_models import AgentGraphDraft
        from taskonaut.models import Connection

        child = AgentGraphDefinition(
            id="child", name="Child", entry_node_id="read", nodes=(node("read", "Read", CHAT_MODEL),),
            edges=(AgentEdge(id="finish", source_node_id="read", on_outcome="done", target_node_id=None),),
        )
        child_ref = (await self.publish(child)).graph
        default = "/api/agent-graphs/default"
        self.assertEqual((await self.client.put(default, json=child_ref.model_dump(mode="json"))).status_code, 200)
        parent = root_graph("parent", subworkflow_node(
            child.id, revision=None, terminal_maps={"finish": SubworkflowTerminalMap(outcome="success")},
        ))
        ref = (await self.publish(parent)).graph
        messages = "/api/sessions/session/messages"
        first = await self.client.post(messages, json={"prompt": "Run the child", "request_key": "parent", "graph": ref.model_dump(mode="json")})
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(first.json()["connections"], [])
        next_child = child.model_copy(update={"nodes": (DeterministicNode(
            id="read", label="Read project", operation="gitlab_project", grant_id="extra", outcomes=("done",), success_outcome="done",
        ),)})
        database = self.runtime.database
        async with database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await db.get(AgentGraphDraft, child.id)
            saved = await database.graphs.save(next_child, draft.version, actor, transaction=db)
            revision = (await database.graphs.publish(child.id, saved.version, actor, transaction=db)).graph
            db.add(Connection(
                id="extra", owner_id="actor", kind="gitlab", name="New account", shared=True,
                enabled=True, read_only=True, credential=self.runtime.security.seal("fixture"),
            ))
        self.assertEqual((await self.client.put(default, json=revision.model_dump(mode="json"))).status_code, 200)
        url = f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections"
        fresh = await self.client.get(url, params={"visibility": "private"})
        self.assertEqual([row["id"] for row in fresh.json()["connections"]], ["extra"])
        existing = await self.client.get(url, params={"session_id": "session"})
        self.assertEqual(existing.status_code, 200, existing.text)
        self.assertEqual((existing.json()["connections"], existing.json()["missing_required"]), ([], 1))
        refused = await self.client.post(messages, json={"prompt": "Run again", "request_key": "parent-again"})
        self.assertIn(refused.status_code, (403, 409), refused.text)
        async with database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)

    async def test_chat_cannot_inherit_an_api_only_grant_and_preview_uses_session_visibility(self):
        from taskonaut.agent_graph_contracts import ConnectorToolRef
        from taskonaut.models import Connection

        process = graph(entries())
        process = process.model_copy(update={"nodes": tuple(
            n.model_copy(update={"tools": (ConnectorToolRef(
                operation="gitlab_project", grant_id="dialog-read" if n.id == "first" else "api-read", required=True,
            ),)}) if n.id in {"first", "api_step"} else n
            for n in process.nodes
        )})
        ref = (await self.publish(process)).graph
        database = self.runtime.database
        async with database.sessions.begin() as db:
            for grant_id in ("dialog-read", "api-read"):
                db.add(Connection(
                    id=grant_id, owner_id="actor", kind="gitlab", name=grant_id,
                    shared=False, enabled=True, read_only=True, credential=self.runtime.security.seal("fixture"),
                ))
        url = f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections"
        preview = await self.client.get(url, params={"session_id": "session"})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual([r["id"] for r in preview.json()["connections"]], ["dialog-read"])
        self.assertEqual((await self.client.get(url, params={"visibility": "shared"})).json()["connections"], [])
        self.assertEqual((await self.client.get(url, params={"session_id": "session", "visibility": "private"})).status_code, 422)
        first = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Run the dialog", "request_key": "restricted", "graph": ref.model_dump(mode="json"),
        })
        self.assertEqual(first.status_code, 202, first.text)
        async with database.sessions() as db:
            turn = await db.get(Turn, first.json()["id"])
            self.assertEqual(json.loads(turn.connections), ["dialog-read"])

    async def test_reviewed_goal_uses_only_exact_private_folder_terms(self):
        from datetime import UTC, datetime, timedelta

        from taskonaut.agent_graph_contracts import ConnectorToolRef, GraphParameter, InputBinding
        from taskonaut.goal_contracts import FolderDelivery
        from taskonaut.models import Connection, SessionFolder, SessionPreference

        graph = same_node_graph()
        process = graph.model_copy(update={
            "parameters": (GraphParameter(key="reviewed_delivery", label="Review", type="boolean"),
                           GraphParameter(key="creation_fields", label="Fields", type="string", default="")),
            "nodes": (graph.nodes[0].model_copy(update={"tools": (
                ConnectorToolRef(operation="gitlab_project", grant_id="repo", required=True),
            )}), graph.nodes[1].model_copy(update={"inputs": {"fields": InputBinding(key="creation_fields")},
                                                  "outcomes": ("blocked",)})),
            "edges": (graph.edges[0], graph.edges[1].model_copy(update={"on_outcome": "blocked"})),
        })
        ref = (await self.publish(process)).graph
        database = self.runtime.database
        async with database.sessions.begin() as db:
            db.add(SessionFolder(id="folder", user_id="actor", name="Project"))
            db.add(Connection(
                id="repo", owner_id="actor", kind="gitlab", name="Project", read_only=False,
                credential=self.runtime.security.seal("fixture"),
                policy=json.dumps({"product": {"provider": "gitlab", "account_scope": "full"}}),
            ))
        profile = FolderDelivery.model_validate({
            "folder_id": "folder", "graph_id": ref.id, "revision": ref.revision,
            "terms": {
                "version": 1, "allowed_targets": ["grant:repo"], "allowed_effects": ["read", "write", "publish"],
                "deadline": datetime.now(UTC) + timedelta(hours=1), "acceptance_phase": "source",
                "acceptance_policy": {"kind": "delivery", "grant_id": "repo", "project_id": "123",
                                      "target_branch": "main"},
            },
        })
        async with database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            actor.preferences = json.dumps({"general": {"folder_deliveries": [profile.model_dump(mode="json")]}})
        url = "/api/sessions/session/messages"
        request = {"prompt": "Fix the report", "request_key": "folder-resume:example", "expected_visibility": "private",
                   "delivery_intent": {"project_id": "123", "target_branch": "main", "terms_digest": "0" * 64},
                   "graph": ref.model_dump(mode="json"), "parameters": {"reviewed_delivery": True}}
        denied = await self.client.post(url, json=request)
        self.assertEqual(denied.status_code, 409, denied.text)
        async with database.sessions.begin() as db:
            self.assertIsNone(await db.get(Goal, "session"))
            db.add(SessionPreference(user_id="actor", session_id="session", folder="Project"))
        preview = await self.client.get(f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections",
                                        params={"session_id": "session"})
        self.assertEqual(preview.status_code, 200, preview.text)
        stale = await self.client.post(url, json=request)
        self.assertEqual(stale.status_code, 409, stale.text)
        request["delivery_intent"] = preview.json()["reviewed_target"]
        receipt = "/api/sessions/session/delivery-receipt"
        self.assertIs((await self.client.post(receipt, json=request)).json(), False)
        start = await self.client.post(url, json=request)
        self.assertEqual(start.status_code, 202, start.text)
        self.assertIs((await self.client.post(receipt, json=request)).json(), True)
        for change in ({"request_key": "different"}, {"prompt": "Different"},
                       {"delivery_intent": {**request["delivery_intent"], "project_id": "456"}}):
            self.assertIs((await self.client.post(receipt, json=request | change)).json(), False)
        replay = await self.client.post(url, json=request)
        self.assertEqual(replay.json()["id"], start.json()["id"])
        async with database.sessions() as db:
            goal = await db.get(Goal, "session")
            self.assertEqual(database.security.unseal(goal.objective).decode(), request["prompt"])
            self.assertEqual(database.goals.contract(goal).terms, profile.terms)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)
        from taskonaut.agent_graph_contracts import NodeResult, persisted_content_digest
        from taskonaut.agent_graph_instance import admitted_parameters
        from taskonaut.agent_graph_models import AgentGraphDraft
        from taskonaut.goal_models import GoalTurn

        root = start.json()["id"]
        fields = '{"Area":"Tools"}'
        async with database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await db.get(AgentGraphDraft, ref.id)
            changed = process.model_copy(update={"parameters": (
                process.parameters[0], process.parameters[1].model_copy(update={"folder_defaults": {"Project": fields}}),
            )})
            saved = await database.graphs.save(changed, draft.version, actor, transaction=db)
            await database.graphs.publish(ref.id, saved.version, actor, transaction=db)
            session = await db.get(Session, "session")
            session.active_turn, session.status = None, "idle"
            original = await db.get(Turn, root)
            original.status, original.result_accepted = "completed", True
            goal = await db.get(Goal, "session")
            goal.status, goal.turns = "blocked", 1
            (await db.get(GoalTurn, root)).settled = True
            run = await db.get(AgentGraphRun, root)
            run.state, run.node_id, run.visit = "completed", "second", 2
            for ordinal, name, outcome in [(1, "first", "done"), (2, "second", "blocked")]:
                visit = await db.get(AgentGraphVisit, (root, ordinal))
                if not visit:
                    visit = AgentGraphVisit(turn_id=root, ordinal=ordinal, node_id=name)
                    db.add(visit)
                raw = NodeResult(outcome=outcome, summary="Missing field").model_dump_json()
                visit.output = database.security.seal(raw)
                visit.output_digest = persisted_content_digest(raw)
                visit.conversation_ref = "conversation"
        resume = {"prompt": "/goal resume", "request_key": "resume", "goal_generation": 1, "goal_status": "blocked"}
        async with database.sessions.begin() as db:
            self.assertIsNone(await database.goals.folder_origin(db, await db.get(Turn, root)))
            db.add(SessionFolder(id="different", user_id="actor", name="Other"))
            (await db.get(SessionPreference, ("actor", "session"))).folder = "Other"
        async with database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            actor.preferences = json.dumps({"general": {"folder_deliveries": [
                profile.model_dump(mode="json"),
                profile.model_copy(update={"folder_id": "different"}).model_dump(mode="json"),
            ]}})
        refused = await self.client.post(url, json=resume)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("original folder", refused.text)
        async with database.sessions.begin() as db:
            (await db.get(SessionPreference, ("actor", "session"))).folder = "Project"
        response = await self.client.post(url, json=resume)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual((await self.client.post(url, json=resume)).json(), response.json())
        async with database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 2)
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.generation, goal.status), (1, "active"))
            successor = await db.get(Turn, goal.source_turn_id)
            self.assertEqual(await database.goals.folder_origin(db, successor), root)
            self.assertEqual((await admitted_parameters(database, db, root))["creation_fields"], "")
            self.assertEqual((await admitted_parameters(database, db, successor.id))["creation_fields"], fields)

    async def test_saved_review_parameter_does_not_start_a_goal(self):
        from taskonaut.agent_graph_contracts import GraphParameter

        process = same_node_graph().model_copy(update={"parameters": (
            GraphParameter(key="reviewed_delivery", label="Review", type="boolean"),
        )})
        ref = (await self.publish(process)).graph
        response = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Explain the report", "request_key": "ordinary", "expected_visibility": "private",
            "graph": ref.model_dump(mode="json"), "parameters": {"reviewed_delivery": True},
        })
        self.assertEqual(response.status_code, 202, response.text)
        async with self.runtime.database.sessions() as db:
            self.assertIsNone(await db.get(Goal, "session"))

    async def test_goal_launch_uses_the_instance_and_controls_do_not_replace_it(self):
        from taskonaut.agent_graph_contracts import GraphParameter

        process = same_node_graph().model_copy(update={"parameters": (
            GraphParameter(key="ticket", label="Ticket", type="string", required=True),
        )})
        ref = (await self.publish(process)).graph
        url = "/api/sessions/session/messages"
        request = {"prompt": "/goal Summarize the report", "request_key": "test-goal", "graph": ref.model_dump(mode="json")}
        invalid = await self.client.post(url, json=request)
        self.assertEqual(invalid.status_code, 422, invalid.text)
        request["parameters"] = {"ticket": "REPORT-14"}
        start = await self.client.post(url, json=request)
        self.assertEqual(start.status_code, 202, start.text)
        replay = await self.client.post(url, json=request)
        self.assertEqual(replay.json()["id"], start.json()["id"])
        state = (await self.client.get("/api/sessions/session/agent-graph")).json()
        self.assertTrue(state["instance"])
        self.assertEqual(state["parameters"], request["parameters"])
        stopped = await self.client.post(url, json={
            "prompt": "/goal pause", "request_key": "test-pause", "goal_generation": 1, "goal_status": "active",
        })
        self.assertEqual(stopped.status_code, 202, stopped.text)
        self.assertEqual((await self.client.get("/api/sessions/session/agent-graph")).json(), state)

    async def test_swarm_wakes_and_browser_followups_use_the_original_authorized_mission(self):
        from taskonaut.agent_graph_contracts import ConnectorToolRef, GraphParameter
        from taskonaut.agent_graph_instance import admitted_parameters
        from taskonaut.agent_graph_models import AgentGraphDefault
        from taskonaut.models import Connection

        base = same_node_graph()
        process = base.model_copy(update={"nodes": (
            base.nodes[0].model_copy(update={"tools": (ConnectorToolRef(operation="gitlab_project", required=True),)}),
            base.nodes[1],
        ), "parameters": (
            GraphParameter(key="ticket", label="Ticket", type="string", required=True),
            GraphParameter(key="count", label="Count", type="integer", default=8),
        )})
        database = self.runtime.database
        async with database.sessions.begin() as db:
            db.add(Connection(
                id="team-read", owner_id="actor", kind="gitlab", name="Team repo", shared=True,
                enabled=True, read_only=True, credential=self.runtime.security.seal("fixture"),
            ))
        ref = (await self.publish(process)).graph
        values = {"ticket": "UI-3", "count": 0}
        result = await self.client.post("/api/swarms", json={
            "prompt": "Review the report together", "request_key": "swarm-inputs", "workers": 2,
            "graph": ref.model_dump(mode="json"), "parameters": values, "connections": ["team-read"],
        })
        self.assertEqual(result.status_code, 200, result.text)
        root = result.json()["session"]["id"]
        async with database.sessions() as db:
            turns = list(await db.scalars(select(Turn)))
            self.assertEqual(len(turns), 3)
            for turn in turns:
                self.assertEqual(await admitted_parameters(database, db, turn.id), values)
                self.assertEqual(json.loads(turn.connections), ["team-read"])
            member = next(turn.session_id for turn in turns if turn.session_id != root)
        other = (await self.publish(graph(entries()))).graph.model_dump(mode="json")
        self.assertEqual((await self.client.put("/api/agent-graphs/default", json=other)).status_code, 200)
        async with database.sessions.begin() as db:
            db.add(AgentGraphDefault(
                id=f"session:{member}", graph_id=ref.id, revision=ref.revision,
                selection=ModelSelection(model=API_MODEL).model_dump_json(),
            ))
        for session_id in (root, member):
            configuration = f"/api/sessions/{session_id}/agent-graph"
            state = await self.client.get(configuration)
            self.assertEqual(state.status_code, 200, state.text)
            self.assertEqual(state.json(), {
                "graph": ref.model_dump(mode="json"), "latest": False, "selection": None, "instance": True, "parameters": values, "youtrack_issue": None,
                "process_withdrawn": False,
                "pinned_graph": {
                    "graph": ref.model_dump(mode="json"), "name": "Same node", "allow_entry_override": True,
                    "entry": {"id": "first", "label": "01", "kind": "agent",
                              "selection": {"model": CHAT_MODEL, "effort": None}},
                },
            })
            self.assertEqual((await self.client.put(configuration, json={"graph": other})).status_code, 409)
        preview = f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections"
        account = await self.client.get(preview, params={"session_id": member})
        self.assertEqual(account.status_code, 200, account.text)
        self.assertEqual([(item["id"], item["name"]) for item in account.json()["connections"]], [("team-read", "Team repo")])
        messages = f"/api/sessions/{member}/messages"
        request = {"prompt": "Continue the review", "request_key": "team-followup"}
        for changed in ({"connections": []}, {"connections": ["other"]}, {"parameters": {"count": 1}}, {"graph": other}):
            self.assertEqual((await self.client.post(messages, json={**request, **changed})).status_code, 409)
        followup = await self.client.post(messages, json=request)
        self.assertEqual(followup.status_code, 202, followup.text)
        repeated = await self.client.post(messages, json=request)
        self.assertEqual(repeated.json()["id"], followup.json()["id"])
        async with database.sessions.begin() as db:
            turn = await db.get(Turn, followup.json()["id"])
            self.assertEqual(turn.model, CHAT_MODEL)
            self.assertEqual(json.loads(turn.connections), ["team-read"])
            self.assertEqual(await admitted_parameters(database, db, turn.id), values)
            (await db.get(Connection, "team-read")).enabled = False
        denied = await self.client.post(messages, json={**request, "request_key": "team-revoked"})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual((await self.client.get(preview, params={"session_id": member})).status_code, 403)
        async with database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 4)

    async def test_retained_preview_validates_the_admitted_override_not_the_retired_published_model(self):
        process = AgentGraphDefinition(
            id="override", name="Override", entry_node_id="read", allow_entry_override=True,
            nodes=(node("read", "Read", CHAT_MODEL),),
            edges=(AgentEdge(id="end", source_node_id="read", on_outcome="done", target_node_id=None),),
        )
        ref = (await self.publish(process)).graph
        launch = {"graph": ref.model_dump(mode="json"), "selection": {"model": API_MODEL}, "prompt": "Run with the selected model"}
        start = await self.client.post("/api/swarms", json={**launch, "request_key": "override-swarm", "workers": 2})
        self.assertEqual(start.status_code, 200, start.text)
        swarm = start.json()["session"]["id"]
        start = await self.client.post("/api/sessions/session/messages", json={**launch, "request_key": "override-chat"})
        self.assertEqual(start.status_code, 202, start.text)
        self.runtime.settings.provision_models((API_MODEL,))
        preview = f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections"
        self.assertEqual((await self.client.get(preview, params={"visibility": "private"})).status_code, 422)
        for session_id in ("session", swarm):
            settings = await self.client.get(preview, params={"session_id": session_id})
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertEqual(settings.json()["missing_required"], 0)
            next_turn = await self.client.post(f"/api/sessions/{session_id}/messages", json={
                "prompt": "Continue with the original model", "request_key": "retained-override",
            })
            self.assertEqual(next_turn.status_code, 202, next_turn.text)
            self.assertEqual(next_turn.json()["model"], API_MODEL)
        self.runtime.settings.provision_models(())
        for session_id in ("session", swarm):
            settings = await self.client.get(preview, params={"session_id": session_id})
            self.assertIn(settings.status_code, (409, 422), settings.text)
            next_turn = await self.client.post(f"/api/sessions/{session_id}/messages", json={
                "prompt": "Continue", "request_key": "retired-override",
            })
            self.assertIn(next_turn.status_code, (409, 422), next_turn.text)

    async def test_unlaunched_chat_can_replace_a_retired_saved_model(self):
        ref = (await self.publish(same_node_graph())).graph
        configuration = "/api/sessions/session/agent-graph"
        request = {"graph": ref.model_dump(mode="json"), "selection": {"model": API_MODEL}}
        saved = await self.client.put(configuration, json=request)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.runtime.settings.provision_models((CHAT_MODEL, CRON_MODEL))
        accounts = await self.client.get(
            f"/api/agent-graphs/{ref.id}/revisions/{ref.revision}/connections", params={"session_id": "session"},
        )
        self.assertEqual(accounts.status_code, 200, accounts.text)
        self.assertEqual(accounts.json()["missing_required"], 0)
        self.assertFalse((await self.client.get(configuration)).json()["instance"])
        message = {"prompt": "Run the report", "request_key": "replace-stale", "graph": request["graph"]}
        original = await self.client.post("/api/sessions/session/messages", json=message)
        self.assertEqual(original.status_code, 409, original.text)
        replacement = await self.client.post("/api/sessions/session/messages", json={**message, "selection": {"model": CRON_MODEL}})
        self.assertEqual(replacement.status_code, 202, replacement.text)
        self.assertEqual(replacement.json()["model"], CRON_MODEL)
        pinned = (await self.client.get(configuration)).json()
        self.assertEqual((pinned["instance"], pinned["selection"]["model"]), (True, CRON_MODEL))

    async def test_the_interval_settings_handler_refuses_a_declared_schedule(self):
        from taskonaut.settings_models import SettingAutomation
        from taskonaut.settings_runtime import admit_automation as settings_admit

        publication = await self.publish(graph(entries()))
        async with self.runtime.database.sessions.begin() as db:
            db.add(SettingAutomation(
                id="auto", owner_id="actor", owner_auth_version=1, session_id="session",
                name="Cron", prompt=self.runtime.security.seal("Run the cron entry"),
                model=CHAT_MODEL, connections="[]", interval_minutes=60, paused=False,
                state="ready", revision=1,
                graph_configuration=GraphConfiguration(graph=publication.graph).model_dump_json(),
            ))
        async with self.runtime.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Turn))
        result = await settings_admit(self.runtime, "auto", "occurrence-1")
        # The interval handler carries no authorized Timing: no declaration may
        # be selected by being the only one, and no turn is admitted.
        self.assertEqual(result["status"], "denied", result)
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), before)

        # A committed chat turn is not the missing acknowledgement of a schedule.
        key = hashlib.sha256(b"auto:occurrence-2").hexdigest()
        chat = await self.client.post("/api/sessions/session/messages", json={
            "prompt": "Run the cron entry", "request_key": f"automation:{key}",
            "graph": publication.graph.model_dump(mode="json"),
        })
        self.assertEqual(chat.status_code, 202, chat.text)
        self.assertEqual(await settings_admit(self.runtime, "auto", "occurrence-2"), {"status": "denied"})
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), before + 1)

    async def test_an_external_entry_at_the_dialog_node_keeps_its_published_model(self):
        publication = await self.publish(same_node_graph())
        async with self.runtime.database.sessions.begin() as db:
            from taskonaut.agent_graph_models import AgentGraphDefault

            db.add(AgentGraphDefault(
                id="session:session", graph_id="same-node", revision=1,
                selection=ModelSelection(model=API_MODEL).model_dump_json(),
            ))
        response = await self.client.post("/api/product/runs", json={
            "session_id": "session", "request_key": "api-same-node", "prompt": "API at the dialog node",
            "graph": publication.graph.model_dump(mode="json"),
        })
        self.assertEqual(response.status_code, 202, response.text)
        run, visits, _, turn, _ = await self.first_visit(response.json()["turn_id"])
        self.assertEqual((run.node_id, [visit.node_id for visit in visits]), ("first", ["first"]))
        # The stored dialog override belongs to the dialog source, not to the API.
        self.assertEqual(turn.model, CHAT_MODEL)
        async with self.runtime.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Turn))
        refused = await self.client.post("/api/product/runs", json={
            "session_id": "session", "request_key": "api-same-node-explicit",
            "prompt": "Explicit external model",
            "graph": publication.graph.model_dump(mode="json"),
            "selection": {"model": API_MODEL, "effort": None},
        })
        self.assertEqual(refused.status_code, 422, refused.text)
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), before)

    async def test_api_checks_the_deterministic_entry_connection_before_enqueuing(self):
        from taskonaut.agent_graph_contracts import DeterministicNode, LiteralBinding
        from taskonaut.models import Connection

        process = graph(entries())
        process = process.model_copy(update={"nodes": tuple(
            DeterministicNode(
                id=n.id, label="Read project", operation="gitlab_project", grant_id="api-read",
                inputs={"project_id": LiteralBinding(value=7)}, outcomes=("done",), success_outcome="done",
            ) if n.id == "api_step" else n
            for n in process.nodes
        )})
        ref = (await self.publish(process)).graph
        database = self.runtime.database
        async with database.sessions.begin() as db:
            for grant_id in ("api-read", "other-read"):
                db.add(Connection(
                    id=grant_id, owner_id="actor", kind="gitlab", name=grant_id,
                    shared=False, enabled=True, read_only=True, credential=self.runtime.security.seal("fixture"),
                ))
        request = {
            "session_id": "session", "request_key": "api-project", "prompt": "Read the project",
            "graph": ref.model_dump(mode="json"),
        }
        for selected in ([], ["other-read"]):
            with self.subTest(selected=selected):
                candidate = {**request, "connections": selected}
                if selected:
                    candidate["request_key"] = "api-project-other"
                refused = await self.client.post("/api/product/runs", json=candidate)
                self.assertEqual(refused.status_code, 409, refused.text)
                detail = refused.json()["detail"]
                self.assertEqual(
                    (detail["kind"], detail["reason"], detail["node_id"], detail["operation"]),
                    ("capability_admission_refused", "missing_grant", "api_step", "gitlab_project"),
                )
                async with database.sessions() as db:
                    for table in (Turn, AgentGraphAdmission, AgentGraphRun, AgentGraphVisit):
                        self.assertEqual(await db.scalar(select(func.count()).select_from(table)), 0)
        accepted = await self.client.post("/api/product/runs", json={**request, "connections": ["api-read"]})
        self.assertEqual(accepted.status_code, 202, accepted.text)
        run, visits, _, turn, _ = await self.first_visit(accepted.json()["turn_id"])
        self.assertEqual((run.node_id, [visit.node_id for visit in visits]), ("api_step", ["api_step"]))
        self.assertEqual(json.loads(turn.connections), ["api-read"])

    async def test_an_undeclared_api_source_is_refused_without_a_run(self):
        publication = await self.publish(graph(entries(api=False), with_api_node=False))
        async with self.runtime.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Turn))
        response = await self.client.post("/api/product/runs", json={
            "session_id": "session", "request_key": "api-wrong-source", "prompt": "No API entry",
            "graph": publication.graph.model_dump(mode="json"),
        })
        self.assertEqual(response.status_code, 409, response.text)
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), before)
            self.assertIsNone(await db.scalar(select(AgentGraphAdmission).where(
                AgentGraphAdmission.turn_id == "api-wrong-source",
            )))
        with self.assertRaises(ValidationError):
            ProductRunCreate.model_validate({
                "session_id": "session", "request_key": "api-extra", "prompt": "No entry field",
                "graph": publication.graph.model_dump(mode="json"), "entry_node_id": "api_step",
            })


if __name__ == "__main__":  # pragma: no cover - unittest discovery entrypoint
    unittest.main()
