"""An isolated graph evidence visit is engine state, not a user conversation."""

import unittest
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session as OrmSession

from taskonaut.acceptance_models import AcceptanceDispatch
from taskonaut.agent_graph_evidence_session import EVENT_KIND
from taskonaut.delegation_models import DelegatedSession
from taskonaut.models import Event, Session
from taskonaut.product_routes import ProductReadService, Reader
from taskonaut.swarm_models import SwarmMember


class GraphEvidenceVisibilityTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        for table in (Session.__table__, Event.__table__, SwarmMember.__table__, DelegatedSession.__table__,
                      AcceptanceDispatch.__table__):
            table.create(self.engine)
        self.service = ProductReadService(SimpleNamespace(
            product_history=None, product_files=None, product_identity=None, product_continuations=None,
        ))
        self.reader = Reader(SimpleNamespace(id="owner"))

    def session(self, session_id: str, title: str):
        return Session(
            id=session_id, owner_id="owner", title=title, model="test-model",
            visibility="private", status="running", deleted=False, archived=False,
        )

    def test_evidence_session_is_hidden_from_list_and_detail(self):
        with OrmSession(self.engine) as db:
            db.add_all([
                self.session("conversation", "Conversation"),
                self.session("evidence", "Plan the fix"),
                Event(
                    session_id="evidence", turn_id="evidence-turn", kind=EVENT_KIND,
                    identity="graph-evidence-session:root:1", content="sealed",
                ),
            ])
            db.commit()

            listed = {row[0] for row in db.execute(select(Session.id).where(self.service.visible(self.reader)))}
            self.assertEqual(listed, {"conversation"})
            detail = db.scalar(select(Session.id).where(
                self.service.visible(self.reader, direct_read=True), Session.id == "evidence",
            ))
            self.assertIsNone(detail)


if __name__ == "__main__":
    unittest.main()
