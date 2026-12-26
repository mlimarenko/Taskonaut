"""Tests for isolated_branch contracts, slot release/reclaim, and GitLab bundle checkout."""

import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet
from pydantic import ValidationError
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError
from sqlalchemy import select

from taskonaut.agent_graph_isolation import (
    WorkspaceIsolationConfig,
    WorkspaceRepoAttachment,
    isolated_branch_name,
    safe_mount_dir,
    validate_isolated_branch_fanout,
    validate_isolated_branch_handoff,
    validate_synthesis_handoffs,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Event, Session, Turn, User
from taskonaut.product_gitlab_checkout import (
    GITLAB_CHECKOUT_INSTALL,
    GitLabCheckoutReceipt,
    GitLabCheckoutRequest,
    build_checkout_event,
    gitlab_checkout,
    gitlab_clone_url,
)
from taskonaut.runner_capacity import RunnerCapacity, _context, _resources
from taskonaut.runner_contracts import PreparedRunnerSlot, RunnerScope
from taskonaut.runner_workspace import RunnerBackend, RunnerSandbox
from taskonaut.security import Security
from taskonaut.settings import Settings


def _slot(index: int) -> PreparedRunnerSlot:
    return PreparedRunnerSlot(
        runner_id=f"runner-{index}",
        image="runner@sha256:" + "a" * 64,
        source_sha="b" * 40,
        storage_id=f"storage-{index}",
        helpers_sha256="c" * 64,
        shell_url=f"http://shell-{index}.internal:8080",
        projects_id=f"projects-{index}",
        downloads_id=f"downloads-{index}",
        home_id=f"home-{index}",
        journal_id=f"journal-{index}",
    )


class IsolationContractTests(unittest.TestCase):
    def test_workspace_isolation_config_defaults_and_validation(self):
        cfg = WorkspaceIsolationConfig()
        self.assertEqual((cfg.base_ref, cfg.branch_prefix, cfg.merge_strategy), ("", "taskonaut", "none"))
        custom = WorkspaceIsolationConfig(
            base_ref="release/2026.1", branch_prefix="taskonaut/iso", merge_strategy="stacked_mr",
        )
        self.assertEqual(custom.merge_strategy, "stacked_mr")
        for bad in (
            {"branch_prefix": ""},
            {"branch_prefix": "/leading"},
            {"branch_prefix": "trailing/"},
            {"branch_prefix": "has..dots"},
            {"branch_prefix": "has space"},
            {"branch_prefix": "bad~ref"},
            {"base_ref": "-option"},
            {"base_ref": "a@{b}"},
            {"merge_strategy": "rebase"},
            {"extra_field": True},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                WorkspaceIsolationConfig.model_validate(bad)

    def test_workspace_repo_attachment_mount_dir_validation(self):
        ok = WorkspaceRepoAttachment(
            provider="gitlab", grant_id="grant-1", repository="group/sub/repo",
            ref="main", mount_dir="deps/repo",
        )
        self.assertEqual(ok.mount_dir, "deps/repo")
        for bad_dir in (
            "",
            "/",
            "/workspace/repo",
            "../escape",
            "a/../b",
            "a/./b",
            "a//b",
            "trailing/",
            "has space",
            "has\ttab",
            "has\x00nul",
            "has\\backslash",
            ".git",
            "sub/.git",
            ".taskonaut",
            ".taskonaut/state",
            "sub/.taskonaut",
        ):
            with self.subTest(mount_dir=bad_dir), self.assertRaises(ValidationError):
                WorkspaceRepoAttachment(
                    provider="github", grant_id="g", repository="org/repo", ref="main", mount_dir=bad_dir,
                )
        with self.assertRaises(ValueError):
            safe_mount_dir(".taskonaut/cache")

    def test_isolated_branch_name_deterministic_and_collision_free(self):
        first = isolated_branch_name("run_1", "node_a", 0)
        again = isolated_branch_name("run_1", "node_a", 0)
        self.assertEqual(first, again)
        self.assertTrue(first.startswith("taskonaut/"))
        other_sep = isolated_branch_name("run_1", "node-a", 0)
        other_ord = isolated_branch_name("run_1", "node_a", 1)
        self.assertNotEqual(first, other_sep)
        self.assertNotEqual(first, other_ord)
        prefixed = isolated_branch_name("run/1", "node 2", 3, prefix="custom/iso")
        self.assertTrue(prefixed.startswith("custom/iso/"))
        self.assertNotIn(" ", prefixed)
        for bad_ord in (-1, True):
            with self.assertRaises(ValueError):
                isolated_branch_name("r", "n", bad_ord)

    def test_handoff_fanout_and_synthesis_validation(self):
        b0 = isolated_branch_name("run1", "fan", 0)
        b1 = isolated_branch_name("run1", "fan", 1)
        sha0, sha1 = "a" * 40, "b" * 40
        h0 = validate_isolated_branch_handoff({"branch": b0, "head_sha": sha0, "ordinal": 0}, expected_prefix="taskonaut")
        self.assertEqual((h0.branch, h0.head_sha, h0.ordinal), (b0, sha0, 0))
        with self.assertRaises(ValueError):
            validate_isolated_branch_handoff({"branch": "other/x", "head_sha": sha0}, expected_prefix="taskonaut")
        with self.assertRaises(ValidationError):
            validate_isolated_branch_handoff({"branch": b0, "head_sha": "not-a-sha"})
        fanout = validate_isolated_branch_fanout([
            {"branch": b0, "head_sha": sha0, "ordinal": 0},
            {"branch": b1, "head_sha": sha1, "ordinal": 1},
        ], expected_prefix="taskonaut")
        self.assertEqual(len(fanout), 2)
        with self.assertRaisesRegex(ValueError, "Duplicate isolated branch handoff"):
            validate_isolated_branch_fanout([{"branch": b0, "head_sha": sha0}, {"branch": b0, "head_sha": sha1}])
        with self.assertRaisesRegex(ValueError, "Duplicate isolated branch ordinal"):
            validate_isolated_branch_fanout([
                {"branch": b0, "head_sha": sha0, "ordinal": 0},
                {"branch": b1, "head_sha": sha1, "ordinal": 0},
            ])
        with self.assertRaisesRegex(ValueError, "at least one"):
            validate_synthesis_handoffs([])
        self.assertEqual(len(validate_synthesis_handoffs(fanout)), 2)


class GitLabCheckoutTests(unittest.IsolatedAsyncioTestCase):
    def test_clone_url_and_request_validation_are_generic(self):
        self.assertEqual(
            gitlab_clone_url("https://git.example.test/", "team/sub/service.git"),
            "https://git.example.test/team/sub/service.git",
        )
        for bad_url in (
            "http://git.example.test",
            "https://user:pass@git.example.test",
            "https://git.example.test?token=1",
            "https://git.example.test#frag",
            "",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                gitlab_clone_url(bad_url, "team/repo")
        req = GitLabCheckoutRequest(
            grant_id="gl-grant", base_url="https://code.example.org",
            repository="org/app", ref="develop", mount_dir="vendor/app",
        )
        self.assertEqual(req.directory, "/workspace/vendor/app")
        with self.assertRaises(ValidationError):
            GitLabCheckoutRequest(
                grant_id="gl-grant", base_url="https://code.example.org",
                repository="org/app", ref="develop", mount_dir="../escape",
            )

    async def test_gitlab_checkout_verifies_receipt_and_builds_event(self):
        req = GitLabCheckoutRequest(
            grant_id="gl-1", base_url="https://git.example.test",
            repository="team/service", ref="main", mount_dir="services/api",
        )
        sha = "c" * 40
        bundle = b"synthetic-bundle-bytes"
        expected_bundle_sha = hashlib.sha256(bundle).hexdigest()
        written: list[tuple[str, bytes]] = []
        commands: list[list[str]] = []
        auth_calls = 0

        async def authorize():
            nonlocal auth_calls
            auth_calls += 1

        async def fake_fetch(url, branch, commit, token, dest):
            self.assertEqual(url, "https://git.example.test/team/service.git")
            self.assertEqual(commit, sha)
            self.assertEqual(token, "secret-token")
            dest.write_bytes(bundle)
            return bundle

        async def write_bytes(path, data):
            written.append((path, data))

        async def run_cmd(cmd, timeout=240):
            commands.append(cmd)
            payload = json.loads(cmd[4])
            self.assertEqual(payload["mount_dir"], "services/api")
            self.assertEqual(payload["directory"], "/workspace/services/api")
            self.assertEqual(payload["bundle_sha256"], expected_bundle_sha)
            # Credential must never reach the sandbox command payload.
            self.assertNotIn("secret-token", cmd[4])
            return SimpleNamespace(exit_code=0, stdout=json.dumps(payload["receipt"]))

        workspace = SimpleNamespace(write_bytes=write_bytes, run=run_cmd)
        receipt_dict = await gitlab_checkout(
            workspace, req, token="secret-token", commit_sha=sha,
            marker="marker-1", fetch_fn=fake_fetch, authorize_fn=authorize,
        )
        self.assertEqual(auth_calls, 3)
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0][1], bundle)
        receipt = GitLabCheckoutReceipt.model_validate(receipt_dict)
        self.assertEqual(receipt.directory, "/workspace/services/api")
        self.assertEqual(receipt.commit, sha)
        event = build_checkout_event("s1", "t1", receipt)
        self.assertEqual(event.kind, "workspace_repo_checkout")
        self.assertEqual(json.loads(event.content)["commit"], sha)
        # Mismatched pinned commit refuses before I/O.
        with self.assertRaises(ToolFailed):
            await gitlab_checkout(
                workspace, req.model_copy(update={"commit_sha": "d" * 40}),
                token="secret-token", commit_sha=sha, marker="marker-1", fetch_fn=fake_fetch,
            )

    def test_install_script_rejects_reserved_or_redirected_paths(self):
        for bad_mount in ("../escape", ".taskonaut", ".git", "sub/.taskonaut"):
            payload = json.dumps({
                "mount_dir": bad_mount,
                "directory": f"/workspace/{bad_mount}",
                "bundle": "/tmp/taskonaut-git-" + "0" * 32 + ".bundle",
                "bundle_sha256": "0" * 64,
                "marker": "m",
                "branch": "b",
                "commit": "a" * 40,
                "url": "https://git.example.test/a/b.git",
                "receipt": {},
            })
            proc = subprocess.run(
                [sys.executable, "-I", "-c", GITLAB_CHECKOUT_INSTALL, payload],
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(proc.returncode, 0, bad_mount)


class RunnerInvocationReleaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="runner-iso-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = Settings(_env_file=None, data_dir=directory.name, runner_capacity=[_slot(1), _slot(2)])
        self.db = Database(self.settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.db.engine.dispose)
        async with self.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.scope = RunScope("s1", "t1", "actor", "test", visibility="shared")
        async with self.db.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            db.add(Session(
                id="s1", owner_id="actor", model="test", visibility="shared",
                status="running", active_turn="t1",
            ))
            await db.flush()
            db.add(Turn(
                id="t1", session_id="s1", actor_id="actor", model="test",
                status="running", request_key="t1", request_fingerprint="test",
                prompt="test", workflow_id="t1",
            ))
        self.capacity = RunnerCapacity(self.db)
        self.rs = RunnerScope(actor_id=self.scope.actor_id, workspace_key=self.scope.workspace_key)

    async def test_parallel_invocations_reserve_distinct_slots_and_release_reclaims(self):
        b1, b2 = await asyncio.gather(
            self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-0"),
            self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-1"),
        )
        self.assertNotEqual(b1.workspace_id, b2.workspace_id)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-2")

        alloc1 = await self.capacity.allocation("s1", self.rs, b1.workspace_id, invocation_id="iso-0")
        self.assertIsNotNone(alloc1)
        self.assertEqual(alloc1.invocation_id, "iso-0")

        # Release iso-0; immutable reservation row stays intact.
        async with self.db.sessions.begin() as db:
            self.assertTrue(await self.capacity.release(db, "s1", invocation_id="iso-0"))
            self.assertFalse(await self.capacity.release(db, "s1", invocation_id="iso-0"))

        async with self.db.sessions() as db:
            releases = list(await db.scalars(select(Event).where(Event.kind == "runner_release")))
            reservations = list(await db.scalars(
                select(Event).where(Event.identity == _context("s1", "iso-0")),
            ))
        self.assertEqual(len(releases), 1)
        self.assertEqual(len(reservations), 1)

        # record_preparation after release fails closed.
        with self.assertRaisesRegex(WorkspaceUnavailableError, "released"):
            await self.capacity.record_preparation(alloc1)

        # Reclaim freed slot for iso-2 while iso-1 remains bound.
        b3 = await self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-2")
        self.assertEqual(b3.workspace_id, b1.workspace_id)
        self.assertNotEqual(b3.workspace_id, b2.workspace_id)
        still_b2 = await self.capacity.resolve("s1", self.rs, invocation_id="iso-1")
        self.assertEqual(still_b2.workspace_id, b2.workspace_id)

        # Release and re-allocate the SAME invocation_id cleanly at generation 1.
        async with self.db.sessions.begin() as db:
            self.assertTrue(await self.capacity.release(db, "s1", invocation_id="iso-2"))
        re_b3 = await self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-2")
        alloc_re = await self.capacity.allocation("s1", self.rs, re_b3.workspace_id, invocation_id="iso-2")
        self.assertEqual(alloc_re.generation, 1)

    async def test_legacy_unparseable_reservation_keeps_slot_busy(self):
        async with self.db.sessions.begin() as db:
            db.add_all([
                Event(session_id="s1", turn_id="t1", kind="runner_reservation", identity=res, content="reserved")
                for res in _resources(_slot(1))
            ])
        b = await self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-0")
        self.assertEqual(b.runner_id, "runner-2")

    async def test_sandbox_get_workspace_and_destroy_semantics(self):
        sandbox = RunnerSandbox(self.settings, self.db)
        backend = sandbox.get_workspace(SimpleNamespace(deps=self.scope), ref=None, invocation_id="iso-0")
        self.assertIsInstance(backend, RunnerBackend)
        self.assertEqual(backend.invocation_id, "iso-0")

        binding = await self.capacity.resolve("s1", self.rs, allocate=True, authority=self.scope, invocation_id="iso-0")
        ref = WorkspaceRef(provider="runner", id=binding.workspace_id)

        # Calling destroy(ref) without session_id keeps existing refusal contract.
        with self.assertRaises(WorkspaceUnavailableError):
            await sandbox.destroy(ref)

        # Calling destroy with exact session_id/scope/invocation_id releases the slot.
        await sandbox.destroy(ref, session_id="s1", scope=self.rs, invocation_id="iso-0")
        self.assertIsNone(await self.capacity.allocation("s1", self.rs, binding.workspace_id, invocation_id="iso-0"))

        # Subsequent destroy on already-released slot raises.
        with self.assertRaises(WorkspaceUnavailableError):
            await sandbox.destroy(ref, session_id="s1", scope=self.rs, invocation_id="iso-0")
