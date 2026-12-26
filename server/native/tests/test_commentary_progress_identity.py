"""Commentary progress identity keeps distinct graph visits, idempotent retries.

The dedup identity must account for the canonical run identity (turn plus
visit) so fresh visits on the same turn do not collide with earlier visits,
while a durable retry of the same visit, step and part stays idempotent.
"""

import hashlib
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet
from sqlalchemy import select

from taskonaut.agent_graph_contracts import GraphBinding, GraphReference
from taskonaut.commentary import Commentary
from taskonaut.contracts import RunScope
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Event, Session, Turn, User
from taskonaut.progress import turn_progress
from taskonaut.runtime import Runtime
from taskonaut.security import Security
from taskonaut.settings import Settings

TURN = "turn-progress-identity"


def digest64(value: str = "progress-identity") -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def binding(visit: int) -> GraphBinding:
    return GraphBinding(
        run_id=f"{TURN}:visit:{visit}",
        graph=GraphReference(id="graph", revision=1),
        revision_digest=digest64("revision"),
        manifest_digest=digest64("manifest"),
        node_id="start",
        visit=visit,
        policy_digest=digest64("policy"),
    )


def scope(visit: int | None) -> RunScope:
    return RunScope(
        session_id="session", turn_id=TURN, actor_id="actor", model="model",
        grants=[], graph=binding(visit) if visit is not None else None,
    )


def message(text: str) -> dict[str, str]:
    return {"id": "x", "text": text, "phase": "commentary"}


class CommentaryProgressIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="progress-identity-")
        self.addCleanup(self.directory.cleanup)
        token = Path(self.directory.name) / "runner-token"
        token.write_text("test-runner-token\n")
        self.security = Security(Fernet.generate_key())
        settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model="model",
            runner_bindings=[], runner_capacity=[],
            runner_identity_token_file=token,
            model_routes=[InferenceRoute(alias="model", model="model", transport="litellm")],
        )
        settings.provision_models(("model",))
        self.runtime = Runtime(settings)
        self.addAsyncCleanup(self.runtime.close)
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="model",
                           visibility="private", surface="web", status="running"))
            db.add(Turn(id=TURN, session_id="session", actor_id="actor", model="model",
                        status="running", request_key=TURN, request_fingerprint=digest64("fp"),
                        prompt=self.security.seal(""), workflow_id=TURN, connections='[]'))
            await db.flush()
            self.turn = await db.get(Turn, TURN)
            assert self.turn is not None
        self.commentary = Commentary(self.runtime.database)

    async def saved_identities(self) -> list[str]:
        async with self.runtime.database.sessions() as db:
            return list(await db.scalars(select(Event.identity).where(
                Event.turn_id == TURN, Event.kind == "commentary").order_by(Event.id)))

    async def test_distinct_visits_keep_distinct_progress(self):
        # Visit 1 saves two progress parts at step 1.
        await self.commentary.save(scope(1), 1, [message("First visit, part one."),
                                                   message("First visit, part two.")])
        # A fresh visit on the same turn restarts run_step. Its part must be
        # saved as a distinct row, not dropped as a duplicate of visit 1's part.
        await self.commentary.save(scope(2), 1, [message("Second visit, part one.")])

        identities = await self.saved_identities()
        self.assertEqual(len(identities), 3)
        self.assertEqual(identities, [
            f"commentary:{TURN}:visit:1:1:0", f"commentary:{TURN}:visit:1:1:1",
            f"commentary:{TURN}:visit:2:1:0",
        ])

        progress = await turn_progress(self.runtime, self.turn)
        self.assertEqual([item["text"] for item in progress],
                         ["First visit, part one.", "First visit, part two.",
                          "Second visit, part one."])

    async def test_durable_retry_is_idempotent_within_visit_and_part(self):
        await self.commentary.save(scope(1), 1, [message("Retry-safe progress.")])
        before = await self.saved_identities()

        # Durable retry of the same visit, step and part: same identity, no new row.
        await self.commentary.save(scope(1), 1, [message("Retry-safe progress.")])

        after = await self.saved_identities()
        self.assertEqual(after, before)
        progress = await turn_progress(self.runtime, self.turn)
        self.assertEqual([item["text"] for item in progress], ["Retry-safe progress."])

    async def test_non_graph_scope_keeps_turn_identity(self):
        await self.commentary.save(scope(None), 1, [message("No graph, plain turn identity.")])
        identities = await self.saved_identities()
        self.assertEqual(identities, [f"commentary:{TURN}:1:0"])
