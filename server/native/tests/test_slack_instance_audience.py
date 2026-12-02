import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from taskonaut.slack_audience import audience_context, historical_targets
from taskonaut.slack_audience_reads import SlackAudienceReads


class SlackAudienceInstanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_historical_binding_requires_saved_matching_authority(self):
        actor = SimpleNamespace(id="actor")

        class DB:
            async def get(self, model, key):
                return actor

        async def installation(db, instance_id):
            return {"instance_id": instance_id, "team_id": "T1", "authority": "new"}

        principal = SimpleNamespace(id="actor", grant="grant")
        slack = SimpleNamespace(installation_in=installation)
        row = {"run_id": "run", "instance_id": "one", "connection_authority": "old",
               "team_id": "T1", "channel": "C1", "sender": None, "owner_id": "actor"}
        _, bindings = await historical_targets(slack, DB(), principal, [row])
        self.assertEqual(bindings, [])
        row["connection_authority"] = "new"
        _, bindings = await historical_targets(slack, DB(), principal, [row])
        self.assertEqual(bindings[0][1].connection_authority, "new")
        row["connection_authority"] = None
        _, bindings = await historical_targets(slack, DB(), principal, [row])
        self.assertEqual(bindings, [])

    async def test_signed_evidence_requires_instance_and_authority(self):
        async def authorize(db, grant):
            return SimpleNamespace(kind="slack", individual=False, id="actor", email="")

        async def installation(db, instance_id):
            return {"instance_id": instance_id, "team_id": "T1", "authority": "current"}

        class DB:
            async def execute(self, query, params):
                self.params = params
                return SimpleNamespace(all=list)

        db = DB()
        identity = SimpleNamespace(authorize_admission=authorize, _table=lambda name: name)
        database = SimpleNamespace(_identity=lambda: identity)
        slack = SimpleNamespace(runtime=SimpleNamespace(database=database), installation_in=installation)
        binding = SimpleNamespace(instance_id="one", team_id="T1", channel_id="C1",
                                  connection_authority="current")
        actor = SimpleNamespace(product_grant="grant", slack_channel_evidence=("one", "T1", "C1"))
        self.assertTrue(await audience_context(slack, db, binding, actor))
        actor.slack_channel_evidence = ("other", "T1", "C1")
        self.assertFalse(await audience_context(slack, db, binding, actor))
        self.assertEqual(db.params["instance"], "one")
        binding.connection_authority = "old"
        actor.slack_channel_evidence = ("one", "T1", "C1")
        self.assertFalse(await audience_context(slack, db, binding, actor))

    async def test_same_workspace_and_authority_do_not_share_snapshots_or_tokens(self):
        reads = SlackAudienceReads()
        calls = []

        async def token(installed):
            calls.append(installed.copy())
            return installed["instance_id"]

        async def request(method, url, *, headers, params):
            return {"ok": True, "channel": {
                "id": params["channel"], "is_ext_shared": False,
                "is_private": headers["Authorization"].endswith("second"), "is_channel": True,
            }}

        slack = SimpleNamespace(bot_token=token, connectors=SimpleNamespace(request=request))
        first = {"instance_id": "first", "team_id": "T1", "authority": "same"}
        second = {**first, "instance_id": "second"}
        a = await reads.read(slack, first, "conversations.info", "C1")
        with self.assertRaises(HTTPException):
            reads.cached(second, "conversations.info", "C1")
        b = await reads.read(slack, second, "conversations.info", "C1")
        self.assertFalse(a["channel"]["is_private"])
        self.assertTrue(b["channel"]["is_private"])
        self.assertEqual(calls, [first, second])
        reads.denied(first, "C2")
        with self.assertRaises(HTTPException):
            reads.cached(second, "conversations.info", "C2")

    async def test_authority_change_does_not_reuse_snapshot(self):
        reads = SlackAudienceReads()
        installed = {"instance_id": "first", "team_id": "T1", "authority": "old"}
        reads.denied(installed, "C1")
        with self.assertRaises(HTTPException):
            reads.cached({**installed, "authority": "new"}, "conversations.info", "C1")
