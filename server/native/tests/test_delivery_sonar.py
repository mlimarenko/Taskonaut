"""The delivery Sonar observation reads the branch with the parent turn grant."""

import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace

from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy, DeliverySubject
from taskonaut.acceptance_service import AcceptanceService
from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_models import Goal
from taskonaut.models import Session, Turn

SHA = "a" * 40


class SonarHarness(unittest.IsolatedAsyncioTestCase):
    def harness(self, result):
        calls, grants_read = [], []

        class Database:
            @asynccontextmanager
            async def sessions(self):
                yield self

            async def get(self, model, key):
                if model is Goal:
                    return SimpleNamespace(source_turn_id="parent-turn")
                if model is Turn:
                    return SimpleNamespace(session_id="parent-session", connections=json.dumps(["grant-1"]))
                if model is Session:
                    return SimpleNamespace(owner_id="owner", visibility="private")
                raise AssertionError(model)

            async def resolve_grants(self, db, owner, ids, *, shared_session):
                grants_read.append((owner, ids, shared_session))
                return [Grant(id="grant-1", kind="sonarqube", revision=1, credential="sealed")]

        class Connections:
            async def instance_id_for_grant(self, grant):
                return "instance-uuid"

            async def call(self, name, arguments, **kwargs):
                calls.append((name, arguments, kwargs))
                return result

        connector = Connections()
        database = SimpleNamespace(
            sessions=Database().sessions, get=Database().get, resolve_grants=Database().resolve_grants,
            product_connections=SimpleNamespace(
                instance_id_for_grant=connector.instance_id_for_grant, connectors=connector,
            ),
        )
        return SimpleNamespace(database=database), calls, grants_read

    def subject(self) -> DeliverySubject:
        return DeliverySubject(
            grant_id="delivery", origin="https://gitlab.example.com", project_id="77", iid=50, mr_id=1,
            source_branch="taskonaut/branch", target_branch="main", sha=SHA, pipeline_id=1,
            pipeline_source="merge_request_event", target_protected=True,
        )

    def policy(self) -> DeliveryAcceptancePolicy:
        return DeliveryAcceptancePolicy(
            grant_id="delivery", project_id="77", target_branch="main",
            sonar_project="example:example-app",
        )

    async def test_findings_are_read_with_the_trusted_instance_and_no_legacy_run(self):
        service, calls, grants_read = self.harness({
            "findings": [{
                "key": "AY1", "rule": "docker:S6471", "component": "example:app:Dockerfile.msi",
                "line": 7, "status": "OPEN", "message": "Pin the image by digest.",
            }],
            "coverage": {"total": 1, "returned": 1, "complete": True, "clean": False, "scope": "unresolved"},
        })
        observation = await AcceptanceService._delivery_sonar(
            service, RunScope(session_id="child", turn_id="child-turn", actor_id="owner", model="model"),
            self.subject(), self.policy(),
        )
        self.assertEqual(grants_read, [("owner", ["grant-1"], False)])
        self.assertEqual(calls[0][0], "sonarqube_project_findings")
        self.assertEqual(calls[0][1]["page_size"], 100)
        self.assertEqual(calls[0][2], {"instance_id": "instance-uuid"})
        self.assertEqual(observation["head"], SHA)
        self.assertEqual(observation["coverage"]["complete"], True)
        self.assertEqual(observation["findings"], [{
            "key": "AY1", "rule": "docker:S6471", "path": "example:app:Dockerfile.msi",
            "line": 7, "status": "OPEN", "message": "Pin the image by digest.",
        }])

    async def test_an_incomplete_finding_page_blocks_the_delivery_review(self):
        service, _calls, _grants = self.harness({
            "findings": [], "coverage": {"total": 120, "returned": 0, "complete": False, "clean": False},
        })
        with self.assertRaises(PermissionError):
            await AcceptanceService._delivery_sonar(
                service, RunScope(session_id="child", turn_id="child-turn", actor_id="owner", model="model"),
                self.subject(), self.policy(),
            )


if __name__ == "__main__":
    unittest.main()
