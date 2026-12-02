"""Prepared browser policy: task state, origins, actions, lifetime and cleanup."""

import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import WorkspaceRef
from sqlalchemy import select

from taskonaut.artifacts import artifact_capability
from taskonaut.browser_outcomes import BrowserNotDispatched
from taskonaut.browser_policy import (
    PERMITTED_ACTIONS,
    BrowserWorkspacePolicy,
    for_scope,
    origin_key,
    prepared,
    task_identity,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.links import LinkInput, save_link
from taskonaut.models import Base, Session, SessionLink, User
from taskonaut.security import Security
from taskonaut.settings import Settings

GUEST = Path(__file__).resolve().parents[1] / "browser_guest.py"


def load_guest():
    spec = importlib.util.spec_from_file_location("taskonaut_browser_guest_test", GUEST)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class PolicyContractTests(unittest.TestCase):
    def setUp(self):
        self.scope = RunScope("session", "turn", "actor", "test", visibility="private")
        self.reference = WorkspaceRef(provider="runner", id="desktop:storage")

    def policy(self, origins=("https://example.com/docs", "https://app.internal/x"), **kwargs):
        return prepared(self.reference, self.scope, origins=origins, **kwargs)

    def test_task_identity_is_stable_for_one_conversation_and_separate_across_tasks(self):
        first = task_identity(self.reference, self.scope)
        self.assertEqual(first, task_identity(self.reference, self.scope))
        other = RunScope("other-session", "turn", "actor", "test", visibility="private")
        self.assertNotEqual(first, task_identity(self.reference, other))
        self.assertRegex(first, r"^[0-9a-f]{64}$")

    def test_origins_are_canonical_and_reject_credentials_and_other_schemes(self):
        self.assertEqual(origin_key("https://Example.COM:443/a?b#c"), "https|example.com|443")
        self.assertEqual(origin_key("http://example.com"), "http|example.com|80")
        self.assertIsNone(origin_key("https://user:pass@example.com/"))
        self.assertIsNone(origin_key("file:///etc/passwd"))
        self.assertIsNone(origin_key("javascript:alert(1)"))
        self.assertEqual(self.policy().allowed_origins, ("https|app.internal|443", "https|example.com|443"))

    def test_page_actions_are_limited_by_the_prepared_origins(self):
        policy = self.policy()
        self.assertEqual(policy.allowed_origins, ("https|app.internal|443", "https|example.com|443"))
        self.assertEqual(set(policy.permitted_actions), set(PERMITTED_ACTIONS))
        self.assertNotIn("https|neighbour.invalid|443", policy.allowed_origins)

    def test_unstructured_and_shell_cdp_actions_are_refused(self):
        policy = self.policy()
        self.assertEqual(set(policy.permitted_actions), set(PERMITTED_ACTIONS))
        for action in ("evaluate", "cdp", "shell", "execute_script", None):
            with self.subTest(action=action), self.assertRaises(BrowserNotDispatched):
                policy.require_action(action)

    def test_expired_policy_refuses_before_dispatch(self):
        policy = prepared(self.reference, self.scope, now=time.time() - 120, lifetime=90)
        with self.assertRaises(BrowserNotDispatched):
            policy.require_action("inspect")

    def test_only_task_owned_roots_are_owned(self):
        policy = self.policy()
        self.assertTrue(policy.owns(policy.capture_root + "/shot.png"))
        self.assertTrue(policy.owns(policy.download_root + "/file.zip"))
        self.assertFalse(policy.owns(policy.capture_root))
        self.assertFalse(policy.owns("/hermes-personal-browser/Default/Cookies"))
        self.assertFalse(policy.owns("/home/taskonaut/.taskonaut-browser/Default"))
        self.assertFalse(policy.owns(policy.capture_root + "/../" + "a" * 64 + "/shot.png"))
        self.assertFalse(policy.owns("/workspace/.taskonaut/browser-captures/shot.png"))

    def test_dispatch_view_is_bounded_and_redacted(self):
        view = self.policy().dispatch_view()
        self.assertEqual(set(view), {
            "identity", "allowed_origins", "permitted_actions", "expires_at",
            "capture_root", "download_root", "redacted_traces", "acl_mode", "viewport",
        })
        self.assertTrue(view["redacted_traces"])
        self.assertEqual(view["acl_mode"], "0700")
        self.assertIsNone(view["viewport"])
        self.assertNotIn("cookie", str(view).lower())

    def test_policy_model_refuses_extra_fields(self):
        with self.assertRaises(ValueError):
            BrowserWorkspacePolicy.model_validate({
                **self.policy().model_dump(), "unexpected": True,
            })


class GuestPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guest = load_guest()
        self.scope = RunScope("session", "turn", "actor", "test", visibility="private")
        self.reference = WorkspaceRef(provider="runner", id="desktop:storage")
        self.policy = prepared(
            self.reference, self.scope, origins=("https://example.com",),
        ).dispatch_view()

    def test_guest_refuses_stateful_actions_off_prepared_sites(self):
        self.guest.require_action("click", self.policy)
        self.guest.require_origin("click", "https://example.com/inbox", self.policy)
        for action in ("click", "fill", "type", "key", "scroll"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.guest.require_origin(action, "https://neighbour.invalid/", self.policy)
        for action in ("open", "back", "reload", "tabs", "inspect", "screenshot"):
            self.guest.require_origin(action, "https://neighbour.invalid/", self.policy)
        with self.assertRaises(ValueError):
            self.guest.require_origin("key", "about:blank", self.policy)

    def test_guest_refuses_unstructured_actions_and_keeps_human_path_unrestricted(self):
        with self.assertRaises(ValueError):
            self.guest.require_action("cdp", self.policy)
        self.guest.require_action("cdp", None)
        self.guest.require_origin("click", "https://neighbour.invalid/", None)

    async def test_guest_pins_the_owner_viewport_only_for_task_actions(self):
        page = SimpleNamespace(set_viewport_size=AsyncMock())
        for action in ("open", "click", "fill", "type", "key", "scroll", "reload"):
            page.set_viewport_size.reset_mock()
            await self.guest.apply_viewport(page, {**self.policy, "viewport": [390, 844]}, action)
            page.set_viewport_size.assert_awaited_once_with({"width": 390, "height": 844})
        for action in ("tabs", "inspect", "screenshot", "select"):
            page.set_viewport_size.reset_mock()
            await self.guest.apply_viewport(page, {**self.policy, "viewport": [390, 844]}, action)
            page.set_viewport_size.assert_not_awaited()
        for viewport in (None, "390x844", [390], [0, 844], [390, 9999], "wide"):
            page.set_viewport_size.reset_mock()
            await self.guest.apply_viewport(page, {**self.policy, "viewport": viewport}, "open")
            page.set_viewport_size.assert_not_awaited()
        page.set_viewport_size.reset_mock()
        await self.guest.apply_viewport(page, None, "open")
        page.set_viewport_size.assert_not_awaited()

    def test_cleanup_removes_only_old_task_captures(self):
        with tempfile.TemporaryDirectory(prefix="browser-captures-") as directory:
            root = Path(directory) / "task"
            root.mkdir()
            sibling = Path(directory) / "neighbour"
            sibling.mkdir()
            (sibling / "old.png").write_bytes(b"keep")
            os.utime(sibling / "old.png", (0, 0))
            for index in range(40):
                path = root / f"{index:02}.png"
                path.write_bytes(b"x")
                os.utime(path, (index, index))
            keep_dir = root / "archive"
            keep_dir.mkdir()
            (keep_dir / "old.png").write_bytes(b"keep")
            os.utime(keep_dir / "old.png", (0, 0))
            link = root / "link.png"
            link.symlink_to(sibling / "old.png")
            os.utime(link, (0, 0), follow_symlinks=False)
            self.guest.prune_captures(root)
            remaining = sorted(path.name for path in root.iterdir())
            self.assertEqual(len([name for name in remaining if name.endswith(".png") and name[0].isdigit()]), 32)
            self.assertIn("archive", remaining)
            self.assertIn("link.png", remaining)
            self.assertEqual((keep_dir / "old.png").read_bytes(), b"keep")
            self.assertEqual((sibling / "old.png").read_bytes(), b"keep")


class PolicyDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="browser-policy-")
        self.addCleanup(self.directory.cleanup)
        self.settings = Settings(_env_file=None, data_dir=self.directory.name)
        self.database = Database(self.settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private"))
            await db.flush()
            db.add(SessionLink(id="link", session_id="session", actor_id="actor", kind="source",
                               url="https://example.com/docs", title="Docs", origin_trusted=True))
        self.scope = RunScope("session", "turn", "actor", "test", visibility="private")
        self.reference = WorkspaceRef(provider="runner", id="desktop:storage")

    async def test_prepared_origins_come_from_server_side_session_links(self):
        policy = await for_scope(self.database, self.scope, self.reference, starting=False)
        self.assertEqual(policy.allowed_origins, ("https|example.com|443",))
        self.assertNotIn("https|neighbour.invalid|443", policy.allowed_origins)

    async def test_another_conversations_links_do_not_prepare_this_task(self):
        async with self.database.sessions.begin() as db:
            db.add(Session(id="other", owner_id="actor", model="test", visibility="private"))
            await db.flush()
            db.add(SessionLink(id="other-link", session_id="other", actor_id="actor", kind="source",
                               url="https://neighbour.invalid/", title="Neighbour", origin_trusted=True))
        policy = await for_scope(self.database, self.scope, self.reference, starting=False)
        self.assertNotIn("https|neighbour.invalid|443", policy.allowed_origins)

    async def test_model_link_attachment_cannot_prepare_browser_origins(self):
        actor = await self.database.user("actor")
        capability = artifact_capability(self.database, None)
        attach_link = next(
            tool for tool in capability.tools if getattr(tool, "__name__", "") == "attach_link"
        )
        with patch.object(self.database, "authorize_scope", AsyncMock(return_value=[])):
            await attach_link(
                RunContext(deps=self.scope, model=TestModel(), usage=RunUsage()),
                "https://model.invalid/page", "source",
            )
        async with self.database.sessions() as db:
            model_link = await db.scalar(select(SessionLink).where(
                SessionLink.session_id == "session", SessionLink.url == "https://model.invalid/page",
            ))
            self.assertIsNotNone(model_link)
            self.assertFalse(bool(model_link.origin_trusted))
        policy = await for_scope(self.database, self.scope, self.reference, starting=False)
        self.assertNotIn("https|model.invalid|443", policy.allowed_origins)

        # The owner re-attaching the model's own link upgrades exactly that row.
        await save_link(
            self.database, actor, "session",
            LinkInput(kind="source", url="https://model.invalid/page"), origin_trusted=True,
        )
        policy = await for_scope(self.database, self.scope, self.reference, starting=False)
        self.assertIn("https|model.invalid|443", policy.allowed_origins)

        await save_link(
            self.database, actor, "session",
            LinkInput(kind="source", url="https://owner.invalid/page"), origin_trusted=True,
        )
        policy = await for_scope(self.database, self.scope, self.reference, starting=False)
        self.assertIn("https|owner.invalid|443", policy.allowed_origins)


if __name__ == "__main__":
    unittest.main()
