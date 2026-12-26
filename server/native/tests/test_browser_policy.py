"""Prepared browser policy: task state, origins, actions, lifetime and cleanup."""

import importlib.util
import os
import shutil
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
    attach,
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
CHROME = shutil.which("google-chrome") or shutil.which("chromium")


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

    def test_keyboard_sequence_requires_permitted_key_input(self):
        sealed = self.policy(mutations=False)
        self.assertNotIn("key", sealed.permitted_actions)
        with self.assertRaises(BrowserNotDispatched):
            attach(sealed, {"action": "inspect", "keyboard_sequence": [{"key": "Tab"}]})
        # A sequence-free inspect still travels with the read-only policy.
        attached = attach(sealed, {"action": "inspect"})
        self.assertEqual(attached["action"], "inspect")
        self.assertIn("policy", attached)
        # With mutations permitted the sequence is carried unchanged.
        carried = attach(self.policy(), {"action": "inspect", "keyboard_sequence": [{"key": "Tab"}]})
        self.assertEqual(carried["keyboard_sequence"], [{"key": "Tab"}])
        self.assertIn("policy", carried)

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


class GuestObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guest = load_guest()

    async def test_inspect_rejects_malformed_focus_targets_before_page_access(self):
        malformed = (
            None, "textbox:Email", [], {}, {"role": "textbox"},
            {"name": "Email"}, {"role": "textbox", "name": "Email", "extra": True},
            {"role": 1, "name": "Email"}, {"role": "textbox", "name": 2},
            {"role": "not-a-role", "name": "Email"},
            {"role": "textbox", "name": ""}, {"role": "textbox", "name": "   "},
            {"role": "textbox", "name": "x" * 301},
        )
        for target in malformed:
            with self.subTest(target=target), self.assertRaises(ValueError):
                await self.guest.perform(
                    SimpleNamespace(), {"action": "inspect", "focus_target": target},
                    time.time() + 10, os.environ, None,
                )
        self.assertEqual(
            self.guest.parse_focus_target({"role": "textbox", "name": "Email"}),
            ("textbox", "Email"),
        )

    async def test_inspect_rejects_malformed_keyboard_sequences_before_page_access(self):
        malformed = (
            None, "Tab", [], [{}], [{"key": "Control+c"}], [{"key": "Tab", "extra": 1}],
            [{"key": "Tab", "require_in_view": "yes"}],
            [{"key": "Tab"} for _ in range(17)],
        )
        for sequence in malformed:
            with self.subTest(sequence=sequence), self.assertRaises(ValueError):
                await self.guest.perform(
                    SimpleNamespace(), {"action": "inspect", "keyboard_sequence": sequence},
                    time.time() + 10, os.environ, None,
                )
        with self.assertRaises(ValueError):
            await self.guest.perform(
                SimpleNamespace(), {"action": "tabs", "keyboard_sequence": [{"key": "Tab"}]},
                time.time() + 10, os.environ, None,
            )
        self.assertEqual(
            self.guest.parse_aria_node('- button "Quote \\"Me\\"": X'),
            ("button", 'Quote "Me"'),
        )
        self.assertEqual(self.guest.parse_aria_node("- textbox"), ("textbox", ""))

    async def test_guest_refuses_keyboard_sequence_when_the_policy_withholds_key_input(self):
        withheld = {
            "expires_at": time.time() + 60,
            "allowed_origins": ["https|local.test|443"],
            "permitted_actions": ["inspect", "tabs"],
        }
        with self.assertRaises(ValueError):
            await self.guest.perform(
                SimpleNamespace(),
                {"action": "inspect", "keyboard_sequence": [{"key": "Tab"}], "policy": withheld},
                time.time() + 10, os.environ, None,
            )

    async def test_keyboard_sequence_refuses_a_foreign_origin_after_a_press(self):
        class NavigatingPage:
            def __init__(self):
                self.url = "https://local.test/start"
                self.pressed = []

            @property
            def keyboard(self):
                return self

            async def press(self, key):
                self.pressed.append(key)
                self.url = "https://neighbour.invalid/after"

        page = NavigatingPage()
        policy = {
            "expires_at": time.time() + 60,
            "allowed_origins": ["https|local.test|443"],
            "permitted_actions": ["inspect", "key"],
        }
        with self.assertRaises(ValueError):
            await self.guest.observe_keyboard_sequence(
                page, [{"key": "Enter", "require_in_view": False}], policy=policy,
            )
        self.assertEqual(page.pressed, ["Enter"])

    async def test_inspect_reports_the_final_url_after_a_navigating_press(self):
        class BodyLocator:
            async def aria_snapshot(self, timeout=None):
                assert timeout == 5000
                return "- textbox"

        class FocusLocator:
            async def count(self):
                return 0

        class NavigatingPage:
            def __init__(self):
                self.url = "https://local.test/form"

            def locator(self, selector):
                return BodyLocator() if selector == "body" else FocusLocator()

            async def evaluate(self, script):
                if "document.title" in script:
                    return "Form"
                return {"viewport": {"width": 320, "height": 480}, "horizontal_overflow": 0}

            @property
            def keyboard(self):
                return self

            async def press(self, key):
                self.url = "https://local.test/after"

        page = NavigatingPage()
        policy = {
            "expires_at": time.time() + 60,
            "allowed_origins": ["https|local.test|443"],
            "permitted_actions": ["inspect", "key"],
        }
        values = await self.guest.inspect_observation(
            page, keyboard_sequence=[{"key": "Enter", "require_in_view": False}], policy=policy,
        )
        self.assertEqual(values["url"], "https://local.test/after")
        self.assertFalse(values["url_truncated"])
        self.assertEqual(len(values["keyboard_results"]), 1)

    async def test_inspect_refuses_when_navigation_changes_the_url(self):
        class NavigatingPage:
            url = "https://local.test/before"

            def locator(self, selector):
                assert selector == "body"
                return self

            async def aria_snapshot(self, timeout=None):
                assert timeout == 5000
                self.url = "https://local.test/after"
                return "- heading"

        with self.assertRaises(ValueError):
            await self.guest.inspect_observation(NavigatingPage())

    async def test_inspect_observes_focus_only_when_unique_visible_and_document_focused(self):
        class Locator:
            def __init__(self, page, count=1, visible=True, matches=True):
                self.page, self.focus_count = page, count
                self.visible, self.matches = visible, matches

            async def count(self):
                return self.focus_count

            async def is_visible(self):
                return self.visible

            async def evaluate(self, script):
                return self.page.document_focused and self.matches

        class FocusPage:
            def __init__(self, document_focused=True, **locator):
                self.document_focused = document_focused
                self.locator = Locator(self, **locator)

            def get_by_role(self, role, name, exact):
                assert (role, name, exact) == ("textbox", "Email", True)
                return self.locator

        target = ("textbox", "Email")
        self.assertEqual(await self.guest.observe_focus(FocusPage(), target), (True, None))
        self.assertEqual(await self.guest.observe_focus(FocusPage(count=0), target), (False, False))
        self.assertEqual(await self.guest.observe_focus(FocusPage(count=2), target), (False, False))
        self.assertEqual(await self.guest.observe_focus(FocusPage(visible=False), target), (False, False))
        self.assertEqual(await self.guest.observe_focus(FocusPage(matches=False), target), (False, None))
        page = FocusPage(document_focused=False)
        self.assertEqual(await self.guest.observe_focus(page, target), (False, None))


@unittest.skipUnless(CHROME, "local Chromium is required for inspect observation proof")
class GuestChromiumObservationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        self.guest = load_guest()
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(
            executable_path=CHROME, headless=True,
        )
        self.context = await self.browser.new_context(viewport={"width": 320, "height": 480})
        self.page = await self.context.new_page()

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def inspect(self, **extra):
        return await self.guest.perform(
            self.browser, {"action": "inspect", **extra}, time.time() + 15, os.environ,
            lambda phase: None,
        )

    async def test_real_chromium_reports_viewport_overflow_and_keyboard_focus(self):
        await self.page.set_content(
            "<style>html,body{margin:0}#wide{width:520px;height:40px}</style>"
            '<input aria-label="Email"><button>Save</button><div id="wide">wide</div>'
        )
        target = {"role": "textbox", "name": "Email"}
        before = await self.inspect(focus_target=target)
        self.assertEqual(before["viewport"], {"width": 320, "height": 480})
        self.assertEqual(before["horizontal_overflow"], 200)
        self.assertFalse(before["focused"])

        plain = await self.inspect()
        self.assertEqual(plain["viewport"], {"width": 320, "height": 480})
        self.assertEqual(plain["horizontal_overflow"], 200)
        self.assertNotIn("focused", plain)

        await self.page.keyboard.press("Tab")
        focused = await self.inspect(focus_target=target)
        self.assertTrue(focused["focused"])
        self.assertEqual(
            await self.page.evaluate("document.activeElement.getAttribute('aria-label')"),
            "Email",
        )

    async def test_real_chromium_rejects_ambiguous_and_hidden_focus_targets(self):
        await self.page.set_content(
            '<button>Duplicate</button><button>Duplicate</button>'
            '<input aria-label="Hidden" style="display:none">'
        )
        await self.page.keyboard.press("Tab")
        self.assertFalse((await self.inspect(focus_target={"role": "button", "name": "Duplicate"}))["focused"])
        self.assertFalse((await self.inspect(focus_target={"role": "textbox", "name": "Hidden"}))["focused"])

    async def test_rounded_focus_and_rounded_ancestors_at_narrow_viewport(self):
        target = {"role": "button", "name": "Save"}
        await self.page.set_content(
            '<style>#parent{margin:20px;padding:20px;width:180px;height:100px;'
            'border-radius:24px;overflow:visible}'
            'button{border-radius:12px}'
            'button:focus{outline:2px solid black;outline-offset:3px}</style>'
            '<div id="parent"><button>Save</button></div>'
        )
        await self.page.locator("button").focus()
        result = await self.inspect(focus_target=target, focus_geometry=True)
        self.assertEqual(result["viewport"]["width"], 320)
        self.assertTrue(result["focused"])
        self.assertTrue(result["focus_geometry_in_view"])
        await self.page.locator("#parent").evaluate("(e) => e.style.overflow = 'auto'")
        result = await self.inspect(focus_target=target, focus_geometry=True)
        self.assertTrue(result["focused"])
        self.assertFalse(result["focus_geometry_in_view"])
        await self.page.locator("button").evaluate("(e) => { e.style.position = 'relative'; e.style.top = '200px'; }")
        await self.page.locator("#parent").evaluate("(e) => e.scrollTop = 0")
        self.assertTrue(await self.page.evaluate(
            "document.querySelector('button').getBoundingClientRect().top > "
            "document.querySelector('#parent').getBoundingClientRect().bottom"
        ))
        result = await self.inspect(focus_target=target, focus_geometry=True)
        self.assertTrue(result["focused"])
        self.assertFalse(result["focus_geometry_in_view"])

    async def test_focus_geometry_at_narrow_and_desktop_and_clipped(self):
        target = {"role": "button", "name": "Save"}
        for width in (320, 1440):
            await self.page.set_viewport_size({"width": width, "height": 480})
            await self.page.set_content(
                '<style>button{margin:20px;border-radius:0} '
                'button:focus{outline:2px solid rgb(0, 0, 0);outline-offset:3px}</style>'
                '<button>Save</button>'
            )
            await self.page.locator("button").focus()
            result = await self.inspect(focus_target=target, focus_geometry=True)
            self.assertTrue(result["focused"])
            self.assertTrue(result["focus_geometry_in_view"], result)
        await self.page.set_content(
            '<style>#clip{width:80px;height:60px;overflow:hidden}'
            'button{margin:10px;width:100px;border-radius:0}'
            'button:focus{outline:2px solid black;outline-offset:2px}</style>'
            '<div id="clip"><button>Save</button></div>'
        )
        await self.page.locator("button").focus()
        result = await self.inspect(focus_target=target, focus_geometry=True)
        self.assertTrue(result["focused"])
        self.assertFalse(result["focus_geometry_in_view"])
        await self.page.locator("button").evaluate("(e) => e.style.outline = 'none'")
        self.assertFalse((await self.inspect(focus_target=target, focus_geometry=True))["focus_geometry_in_view"])
        await self.page.set_content(
            '<style>body{margin:0}button{border-radius:0}'
            'button:focus{outline:2px solid black;outline-offset:3px}</style><button>Save</button>'
        )
        await self.page.locator("button").focus()
        self.assertFalse((await self.inspect(focus_target=target, focus_geometry=True))["focus_geometry_in_view"])
        await self.page.locator("button").evaluate("(e) => e.style.margin = '20px'")
        await self.page.locator("button").evaluate("(e) => e.style.transform = 'rotate(1deg)'")
        self.assertFalse((await self.inspect(focus_target=target, focus_geometry=True))["focus_geometry_in_view"])
        await self.page.set_content(
            '<style>#scroll{width:140px;height:80px;overflow:auto}'
            '#spacer{height:100px}button{margin:10px;border-radius:0}'
            'button:focus{outline:2px solid black;outline-offset:2px}</style>'
            '<div id="scroll"><div id="spacer"></div><button>Save</button></div>'
        )
        await self.page.locator("button").focus()
        self.assertTrue((await self.inspect(focus_target=target, focus_geometry=True))["focus_geometry_in_view"])
        await self.page.locator("#scroll").evaluate("(e) => e.scrollTop = 0")
        result = await self.inspect(focus_target=target, focus_geometry=True)
        self.assertTrue(result["focused"])
        self.assertFalse(result["focus_geometry_in_view"])

    async def test_real_chromium_keyboard_sequence_records_role_name_and_in_view_geometry(self):
        from taskonaut.browser_policy import BrowserAssertion, BrowserKeyboardStep, evaluate_assertions

        await self.page.set_content(
            '<style>'
            'body{margin:16px}'
            'input,button{display:block;margin:12px;border-radius:0}'
            'input:focus,button:focus{outline:2px solid rgb(0, 0, 0);outline-offset:2px}'
            '#no-outline:focus{outline:none}'
            '</style>'
            '<input aria-label="Email">'
            '<button>Save changes</button>'
            '<button id="no-outline">Cancel</button>'
        )
        steps = (
            BrowserKeyboardStep(key="Tab", role="textbox", expected="Email", require_in_view=True),
            BrowserKeyboardStep(key="Tab", role="button", expected_pattern=r"^Save\b", require_in_view=True),
            BrowserKeyboardStep(key="Tab", role="button", expected="Cancel"),
            BrowserKeyboardStep(key="Shift+Tab", role="button", expected="Save changes", require_in_view=True),
        )
        assertion = BrowserAssertion(kind="keyboard_sequence", steps=steps)
        result = await self.inspect(
            keyboard_sequence=[step.model_dump(mode="json") for step in steps],
        )
        observed = result["keyboard_results"]
        self.assertEqual(len(observed), 4)
        self.assertEqual((observed[0]["role"], observed[0]["name"], observed[0]["focus_geometry_in_view"]),
                         ("textbox", "Email", True))
        self.assertEqual((observed[1]["role"], observed[1]["name"], observed[1]["focus_geometry_in_view"]),
                         ("button", "Save changes", True))
        self.assertEqual((observed[2]["role"], observed[2]["name"], observed[2]["focus_geometry_in_view"]),
                         ("button", "Cancel", False))
        self.assertEqual((observed[3]["role"], observed[3]["name"], observed[3]["focus_geometry_in_view"]),
                         ("button", "Save changes", True))
        verdict = evaluate_assertions(
            [assertion], result["url"], result["snapshot"], truncated=False, keyboard_results=observed,
        )
        self.assertTrue(verdict["passed"], verdict)
        strict_cancel = BrowserAssertion(
            kind="keyboard_sequence",
            steps=(*steps[:2], BrowserKeyboardStep(key="Tab", role="button", expected="Cancel", require_in_view=True), steps[3]),
        )
        self.assertFalse(
            evaluate_assertions(
                [strict_cancel], result["url"], result["snapshot"], truncated=False, keyboard_results=observed,
            )["passed"]
        )

    async def test_real_chromium_keyboard_sequence_reports_the_final_url(self):
        await self.page.set_content(
            '<button>Go</button><script>document.addEventListener("keydown", event => {'
            'if (event.key === "Enter") location.hash = "#after";});</script>'
        )
        before = self.page.url
        result = await self.inspect(keyboard_sequence=[{"key": "Enter", "require_in_view": False}])
        self.assertNotEqual(result["url"], before)
        self.assertTrue(result["url"].endswith("#after"), result["url"])
        self.assertFalse(result["url_truncated"])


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
