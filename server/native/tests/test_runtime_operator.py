import asyncio
import hashlib
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taskonaut.deployment_config import InstallationError
from taskonaut.runtime_operator import current_installation, read_runtime_evidence
from taskonaut.runtime_verification_contracts import NativeRoleOwner


def digest(content):
    return hashlib.sha256(content).hexdigest()


class ProtectedEvidenceTests(unittest.TestCase):
    def test_private_pinned_and_replaced_content(self):
        # Evidence requires protected ancestors, independent of CI's inherited TMPDIR.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = Path(directory) / "evidence"
            path.write_bytes(b'{"status":"ok"}')
            path.chmod(0o600)
            pinned = digest(path.read_bytes())
            self.assertEqual(read_runtime_evidence(path, pinned), {"status": "ok"})
            with self.assertRaises(InstallationError):
                read_runtime_evidence(path, "0" * 64)
            path.write_bytes(b'{"status":"changed"}')
            with self.assertRaises(InstallationError):
                read_runtime_evidence(path, pinned)

    def test_unsafe_file_and_ancestors(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = Path(directory) / "evidence"
            path.write_bytes(b"{}")
            path.chmod(0o600)
            self.assertEqual(read_runtime_evidence(path, digest(b"{}")), {})
            path.chmod(0o644)
            with self.assertRaises(InstallationError):
                read_runtime_evidence(path, digest(b"{}"))
            path.chmod(0o600)
            link = Path(directory) / "link"
            link.symlink_to(path)
            with self.assertRaises(InstallationError):
                read_runtime_evidence(link, digest(b"{}"))
            os.link(path, Path(directory) / "hardlink")
            with self.assertRaises(InstallationError):
                read_runtime_evidence(path, digest(b"{}"))
            path.unlink()
            path.write_bytes(b"x" * 65537)
            path.chmod(0o600)
            with self.assertRaises(InstallationError):
                read_runtime_evidence(path, digest(b"x" * 65537))
            shared = Path(directory) / "shared"
            shared.mkdir()
            shared.chmod(0o777)
            protected = shared / "evidence"
            protected.write_bytes(b"{}")
            protected.chmod(0o600)
            with self.assertRaises(InstallationError):
                read_runtime_evidence(protected, digest(b"{}"))

    def test_changed_metadata_during_read(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = Path(directory) / "evidence"
            path.write_bytes(b"{}")
            path.chmod(0o600)
            self.assertEqual(read_runtime_evidence(path, digest(b"{}")), {})
            real_fstat = os.fstat
            count = 0

            def changed(fd):
                nonlocal count
                result = real_fstat(fd)
                if result.st_ino == path.stat().st_ino:
                    count += 1
                    if count == 2:
                        path.write_bytes(b"[]")
                        os.utime(path, ns=(result.st_atime_ns, result.st_mtime_ns - 1_000_000_000))
                        updated = real_fstat(fd)
                        self.assertEqual(updated.st_size, result.st_size)
                        self.assertNotEqual(updated.st_mtime_ns, result.st_mtime_ns)
                        return updated
                return result

            with patch("taskonaut.runtime_operator.os.fstat", side_effect=changed), self.assertRaises(InstallationError):
                read_runtime_evidence(path, digest(b"{}"))
            self.assertEqual(count, 2)

    def test_untrusted_tmpdir_and_invalid_evidence(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            shared = Path(root) / "shared"
            shared.mkdir(mode=0o700)
            shared.chmod(0o775)
            with patch.object(tempfile, "tempdir", str(shared)), tempfile.TemporaryDirectory(dir="/tmp") as directory:
                path = Path(directory) / "evidence"
                path.write_bytes(b"{}")
                path.chmod(0o600)
                self.assertEqual(read_runtime_evidence(path, digest(b"{}")), {})
                real_fstat = os.fstat

                def foreign_owner(fd):
                    result = real_fstat(fd)
                    if result.st_ino == path.stat().st_ino:
                        values = list(result)
                        values[4] = max(os.geteuid(), 1) + 1
                        return os.stat_result(values)
                    return result

                with patch("taskonaut.runtime_operator.os.fstat", side_effect=foreign_owner), self.assertRaises(InstallationError):
                    read_runtime_evidence(path, digest(b"{}"))
                duplicate = b'{"key":1,"key":2}'
                path.write_bytes(duplicate)
                with self.assertRaises(InstallationError):
                    read_runtime_evidence(path, digest(duplicate))


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = datetime(2026, 1, 1, tzinfo=UTC)
        self.state = {"phase": "initialized", "revision": "a" * 40, "activation_pending": False}
        self.values = {"TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_DATABASE_SCHEMA": "taskonaut",
                       "TASKONAUT_NATIVE_SCHEMA": "taskonaut_n", "TASKONAUT_NATIVE_TASK_QUEUE": "queue",
                       "TASKONAUT_DATABASE_URL": "database", "TASKONAUT_BUILD_SHA": "a" * 40,
                       "TASKONAUT_INSTALLATION_ID": "taskonaut"}
        self.expected = tuple(NativeRoleOwner(role=role, pid=index, backend_start=self.started.isoformat(),
                            source_policy="b" * 64, role_policy="c" * 64)
                              for index, role in enumerate(("api", "broker", "coordinator", "worker"), 1))
        self.rows = [{"pid": owner.pid, "backend_start": self.started, "marked": False,
                      "foreign_binding": False, "coordinator": owner.role == "coordinator",
                      "broker": owner.role == "broker", "unsupported": False} for owner in self.expected]
        self.policies = {"source": "b" * 64, **{owner.role: "c" * 64 for owner in self.expected}}
        self.worker = SimpleNamespace(owner_pid=4, owner_started=self.started.isoformat(),
                                      source_policy="b" * 64, worker_policy="c" * 64, requested_drain=False)
        self.drain = SimpleNamespace(paused=False, generation=3)
        self.db = AsyncMock()
        rows = SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: self.rows))
        policies = SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: self.policies))
        self.db.execute.side_effect = [None, rows, policies]
        self.db.get.return_value = self.drain
        config = SimpleNamespace(product_mode="existing", product_schema="taskonaut", native_schema="taskonaut_n",
                                 native_task_queue="queue", database_url="database")
        db = self.db

        class BoundarySession(AsyncSession):
            async def execute(self, *args, **kwargs):
                return await db.execute(*args, **kwargs)

            async def get(self, *args, **kwargs):
                return await db.get(*args, **kwargs)

        self.runtime = SimpleNamespace(product_config=config, database=SimpleNamespace(
            sessions=async_sessionmaker(class_=BoundarySession),
        ))
        self.patches = [patch("taskonaut.runtime_operator.read_state", return_value=self.state),
                        patch("taskonaut.runtime_operator.configuration", return_value=self.values),
                        patch("taskonaut.product_drain.ProductDrainService._live_workers", new=AsyncMock(return_value=[self.worker]))]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def test_attested_current_owners(self):
        result = await current_installation(self.runtime, self.expected)
        self.assertEqual(result["generation"], 3)
        self.assertEqual([role["role"] for role in result["roles"]], ["api", "broker", "coordinator", "worker"])
        self.assertEqual(result["roles"][-1]["backend_start"], self.started.isoformat())

    async def test_reports_canonical_installation_id_without_an_explicit_value(self):
        self.values.pop("TASKONAUT_INSTALLATION_ID")
        result = await current_installation(self.runtime, self.expected)
        self.assertEqual(result["installation_id"], "taskonaut")

    async def test_caller_transaction_fences_maintenance_until_commit(self):
        maker = self.runtime.database.sessions
        maintenance_lock = asyncio.Lock()
        writer_started = asyncio.Event()

        async def load_state(_model, _key, **options):
            if options.get("with_for_update") == {"read": True}:
                await maintenance_lock.acquire()
            # The ORM identity map may contain a stale state; only a refresh sees the database row.
            if options.get("populate_existing"):
                return self.drain
            return SimpleNamespace(paused=True, generation=2)

        async def maintenance():
            writer_started.set()
            async with maintenance_lock:
                self.drain.generation += 1
                self.drain.paused = True

        self.db.get.side_effect = load_state
        async with maker.begin() as session:
            self.runtime.database.sessions = None  # Any extra checkout must fail.
            result = await current_installation(self.runtime, self.expected, db=session)
            self.assertEqual(result["generation"], 3)
            task = asyncio.create_task(maintenance())
            await writer_started.wait()
            self.assertFalse(task.done())
            self.assertFalse(self.drain.paused)
        # The fixture models PostgreSQL releasing the row lock on outer commit.
        maintenance_lock.release()
        await task
        self.assertTrue(self.drain.paused)

    async def test_stale_owner_is_rejected(self):
        self.rows[-1]["pid"] = 99
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_multiple_workers_are_rejected(self):
        self.rows.append({**self.rows[-1], "pid": 9})
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_multiple_api_owners_are_rejected(self):
        self.rows.append({**self.rows[0], "pid": 9})
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_pending_or_paused_is_rejected(self):
        self.drain.paused = True
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_marked_expected_owner_is_rejected(self):
        self.rows[0]["marked"] = True
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_changed_published_policy_is_rejected(self):
        self.policies["api"] = "d" * 64
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_pending_upgrade_is_rejected(self):
        self.state["upgrade"] = {"phase": "applying"}
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_marked_subordinate_is_excluded_but_unmarked_extra_is_not(self):
        self.rows.append({**self.rows[0], "pid": 9, "marked": True})
        await current_installation(self.runtime, self.expected)
        self.db.execute.side_effect = [None, SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: self.rows)),
                                       SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: self.policies))]
        self.rows[-1]["marked"] = False
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_foreign_binding_and_backend_lifetime_rejected(self):
        self.rows[0]["foreign_binding"] = True
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)
        self.db.execute.side_effect = [None, SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: self.rows))]
        self.rows[0]["foreign_binding"] = False
        self.rows[0]["backend_start"] = datetime(2025, 1, 1, tzinfo=UTC)
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)

    async def test_duplicate_expected_owner_rejected(self):
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, (*self.expected[:3], self.expected[0]))

    async def test_worker_mismatch_is_rejected(self):
        self.worker.worker_policy = "f" * 64
        with self.assertRaises(InstallationError):
            await current_installation(self.runtime, self.expected)
