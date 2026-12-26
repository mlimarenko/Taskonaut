import asyncio
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

from app.connector_errors import ConnectorError

from taskonaut.integrations.youtrack_claim import review_completion_fence, run_work_operation
from taskonaut.integrations.youtrack_delivery import DeliveryDecision


class Effect:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.binding = SimpleNamespace(operation="youtrack_issue_settle", grant_id="grant",
                                       scope=SimpleNamespace(session_id="session"))
        self.database = SimpleNamespace(settings=SimpleNamespace(installation_id="host"))
        self.claimed = False

    async def prepare(self, *args):
        pass

    async def authorize(self):
        pass

    async def claim(self, *args, **kwargs):
        if self.claimed:
            raise PermissionError("already claimed")
        self.claimed = True

    async def acknowledge(self, value):
        pass

    async def observe(self, *args):
        pass


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class ReviewCompletion(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.effect = Effect()
        self.state = {"State": {"name": "Review"}, "Agent": "taskonaut",
                      "Agent Session": "session", "Agent Host": "host"}
        self.comments = [
            {"id": "7-1", "created": 1, "updated": None, "deleted": False,
             "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `host`"},
            {"id": "7-2", "created": 3, "updated": None, "deleted": False,
             "text": "## Сделано\n\n- **Кто:** сессия `session`\n"
                     "- **Коммит:** `" + "a" * 40 + "`\n- **Пайплайн:** https://example.test — `success`\n"
                     "- **Сделано:** source"},
        ]
        self.activities = [
            {"id": "9-1", "timestamp": 2, "field": {"id": "State"}, "added": [{"name": "Review"}]},
            {"id": "9-2", "timestamp": 3, "$type": "CommentActivityItem",
             "field": None,
             "added": [{"id": "7-2", "created": 3}], "removed": [], "target": {"id": "7-2"}},
        ]
        self.writes = []
        self.lost = False
        self.target = {
            "issue_id": "1-1", "id_readable": "TSK-1", "project": {"id": "0-1"},
            "comment_id": "7-1", "state": "In Progress",
            "decision": DeliveryDecision("root", "turn", "1-1", "7-1", "reviewer", "b" * 40,
                                         1, 1, "https://example.test/mr", "https://example.test/pipeline",
                                         True, True, "done", "7-2"),
        }

    def request(self, method, url, params, body):
        path = "/api/issues/1-1"
        if method == "GET":
            if url == path:
                return {"id": "1-1", "idReadable": "TSK-1", "project": {"id": "0-1"},
                        "summary": "Test", "description": "", "created": 1, "updated": 10,
                        "customFields": [{"name": k, "value": v,
                                          "projectCustomField": {"field": {"id": k}}}
                                         for k, v in self.state.items()]}
            if url == path + "/comments":
                return self.comments
            if url == path + "/activities":
                self.assertEqual(params["categories"], "CustomFieldCategory,CommentsCategory")
                self.assertEqual(params["fields"],
                                 "id,timestamp,$type,field(id),added(id,name,created),removed(id),target(id)")
                return self.activities
            if url.startswith(path + "/comments/"):
                return next(c for c in self.comments if c["id"] == url.rsplit("/", 1)[-1])
            raise AssertionError(url)
        self.writes.append(url)
        if url == path + "/comments":
            assert self.effect.claimed
            row = {"id": "7-3", "created": 4, "updated": None, "deleted": False, "text": body["text"]}
            self.comments.append(row)
            self.activities.append({"id": "9-3", "timestamp": 4, "$type": "CommentActivityItem",
                                    "field": None,
                                    "added": [{"id": "7-3", "created": 4}], "removed": [],
                                    "target": {"id": "7-3"}})
            if self.lost:
                raise OSError("lost acknowledgement")
            return row
        if url == "/api/commands":
            self.state["State"] = {"name": "Done"}
            self.activities.append({"id": "9-4", "timestamp": 5, "field": {"id": "State"},
                                    "added": [{"name": "Done"}]})
            return None
        if url == path:
            self.state.update({f["name"]: f["value"] for f in body["customFields"]})
            return None
        raise AssertionError(url)

    async def run_provider(self):
        credentials = {"base_url": "https://example.test", "token": "test", "write": True,
                       "project_ids": ["0-1"]}
        with patch("agent_workspace.youtrack.transport.http_transport", return_value=self.request):
            return await run_work_operation(self.effect, self.target, credentials, shared_account=False)

    async def test_complete_real_work_client(self):
        result = await self.run_provider()
        self.assertEqual(self.writes, ["/api/issues/1-1/comments", "/api/commands", "/api/issues/1-1"])
        self.assertEqual((result["state"], result["submission_comment_id"]), ("Done", "7-2"))
        self.assertEqual(self.effect.once_fence[:1], review_completion_fence("grant", "1-1", "7-2")[:1])

    async def test_review_cannot_replace_the_historical_claim(self):
        self.target["state"] = "Review"
        with self.assertRaises(ConnectorError):
            await self.run_provider()
        self.assertFalse(self.writes)

    async def test_changed_holder_and_stale_submission_refused(self):
        self.state["Agent Session"] = "other"
        with self.assertRaises(ConnectorError):
            await self.run_provider()
        self.assertFalse(self.writes)
        self.state["Agent Session"] = "session"
        self.comments[1]["updated"] = 4
        with self.assertRaises(ConnectorError):
            await self.run_provider()
        self.assertFalse(self.writes)

    async def test_refused_decision_never_writes(self):
        from dataclasses import replace
        self.target["decision"] = replace(self.target["decision"], accepted=False)
        with self.assertRaises(ConnectorError):
            await self.run_provider()
        self.assertFalse(self.writes)

    async def test_holder_change_after_decision_prevents_transition(self):
        request = self.request

        def changed(method, url, params, body):
            result = request(method, url, params, body)
            if method == "POST" and url.endswith("/comments"):
                self.state["Agent Session"] = "other"
            return result

        self.request = changed
        with self.assertRaises(ConnectorError):
            await self.run_provider()
        self.assertEqual(self.writes, ["/api/issues/1-1/comments"])

    async def test_new_review_episode_refused(self):
        self.activities.extend([
            {"id": "9-3", "timestamp": 4, "field": {"id": "State"}, "added": [{"name": "Open"}]},
            {"id": "9-4", "timestamp": 5, "field": {"id": "State"}, "added": [{"name": "Review"}]},
        ])
        with self.assertRaises(ConnectorError):
            await self.run_provider()
        self.assertFalse(self.writes)

    async def test_malformed_activity_refused_before_dispatch(self):
        for field in ([], {"id": None}):
            with self.subTest(field=field):
                self.activities[1]["field"] = field
                with self.assertRaises(ConnectorError) as error:
                    await self.run_provider()
                self.assertFalse(error.exception.dispatched)
                self.assertFalse(self.writes)
        self.activities[1]["field"] = None
        self.activities[0].update({"$type": "CustomFieldActivityItem", "field": None})
        with self.assertRaises(ConnectorError) as error:
            await self.run_provider()
        self.assertFalse(error.exception.dispatched)
        self.assertFalse(self.writes)

    async def test_malformed_native_comment_activity_maps_refusal(self):
        self.activities[1]["target"] = None
        with self.assertRaises(ConnectorError) as error:
            await self.run_provider()
        self.assertFalse(error.exception.dispatched)
        self.assertFalse(self.writes)

    async def test_lost_acknowledgement_never_replays(self):
        self.lost = True
        with self.assertRaises(OSError):
            await self.run_provider()
        with self.assertRaisesRegex(ConnectorError, "submission is no longer current"):
            await self.run_provider()
        self.assertEqual(self.writes, ["/api/issues/1-1/comments"])
