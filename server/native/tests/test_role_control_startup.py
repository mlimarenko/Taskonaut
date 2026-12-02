"""Distributed roles open the protected role-control socket through the canonical entrypoint.

Entrypoint and IPC coverage only: configuration, lifecycle and runtime are stubs, and the
socket, directory checks and status protocol are the real taskonaut.product_role_control code.
"""

import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from taskonaut import cli, message_source_repair, product_deployment, product_start
from taskonaut.product_role_control import DEFAULT_SOCKET, configured_socket, request

IDENTITY = {"role": "worker", "owner_pid": "42", "owner_started": "2026-11-02T00:00:00+00:00"}


class NativeCallerSettings(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_uses_canonical_settings_without_runtime(self):
        product = SimpleNamespace(product_mode="existing")
        @asynccontextmanager
        async def locked():
            yield

        store = SimpleNamespace(logout=AsyncMock(), locked=locked,
                                load=lambda: SimpleNamespace(expires_at=0))
        settings = SimpleNamespace(subscription_store=lambda account: store)
        args = SimpleNamespace(command="subscription", action="logout", account="fixture", data_dir=None)
        with patch.object(cli, "load_dotenv"), patch.object(cli, "load_product_config", return_value=product) as config, \
             patch.object(cli, "_settings", return_value=settings) as projection, \
             patch.object(cli, "Settings", side_effect=AssertionError("unscoped Settings")), \
             patch.object(cli, "Runtime", side_effect=AssertionError("runtime started")), \
             patch("taskonaut.openai_subscription.login", new=AsyncMock()) as login:
            for action in ("login", "status", "logout"):
                args.action = action
                await cli.run(args)
        self.assertEqual(config.call_count, 3)
        self.assertEqual(projection.call_count, 3)
        self.assertTrue(all(call.args == (product,) for call in projection.call_args_list))
        login.assert_awaited_once_with(store)
        store.logout.assert_awaited_once()

    async def test_existing_unsupported_commands_refuse_without_runtime(self):
        product = SimpleNamespace(product_mode="existing", local_rehearsal=False, role="worker")
        with patch.object(cli, "load_dotenv"), patch.object(cli, "load_product_config", return_value=product), \
             patch.object(cli, "_settings", return_value=SimpleNamespace()), \
             patch.object(cli, "require_startable"), patch.object(cli, "Runtime") as runtime:
            for command in ("user", "serve", "worker", "dev"):
                args = SimpleNamespace(command=command, data_dir=None)
                with self.subTest(command=command), self.assertRaises(product_deployment.ProductDeploymentError):
                    await cli.run(args)
            runtime.assert_not_called()

    async def test_standalone_data_dir_is_retained(self):
        settings = SimpleNamespace(data_dir=Path("original"), subscription_store=lambda account: SimpleNamespace(logout=AsyncMock()))
        args = SimpleNamespace(command="subscription", action="logout", account="fixture", data_dir="/data/tmp/example")
        with patch.object(cli, "load_dotenv"), \
             patch.object(cli, "load_product_config", return_value=SimpleNamespace(product_mode="standalone")), \
             patch.object(cli, "Settings", return_value=settings), patch.object(cli, "_settings") as projection:
            await cli.run(args)
        self.assertEqual(settings.data_dir, Path("/data/tmp/example"))
        projection.assert_not_called()

    async def test_existing_local_rehearsal_reaches_runtime_with_canonical_settings(self):
        product = SimpleNamespace(product_mode="existing", local_rehearsal=True, role="standalone")
        settings = SimpleNamespace()
        runtime = SimpleNamespace(settings=settings, start=AsyncMock(side_effect=RuntimeError("fixture stop")))
        args = SimpleNamespace(command="dev", data_dir=None, host="127.0.0.1")
        with patch.object(cli, "load_dotenv"), patch.object(cli, "load_product_config", return_value=product), \
             patch.object(cli, "_settings", return_value=settings), patch.object(cli, "require_startable"), \
             patch.object(cli, "_check_listener") as listener, patch.object(cli, "Runtime", return_value=runtime) as ctor, \
             self.assertRaisesRegex(RuntimeError, "fixture stop"):
            await cli.run(args)
        listener.assert_called_once_with(product, "127.0.0.1")
        ctor.assert_called_once_with(settings, product_config=product)

    async def test_repair_entrypoint_uses_canonical_projection(self):
        product = SimpleNamespace(product_mode="existing")
        settings = SimpleNamespace()
        database = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        runtime = SimpleNamespace(database=database, product=None)
        with patch("taskonaut.product_config.load_product_config", return_value=product), \
             patch.object(product_start, "_settings", return_value=settings) as projection, \
             patch("taskonaut.runtime.Runtime", return_value=runtime) as constructor, \
             patch.object(message_source_repair, "repair_page", new=AsyncMock(return_value={"next_after": None})) as page:
            await message_source_repair.run(False)
        projection.assert_called_once_with(product)
        constructor.assert_called_once_with(settings, product_config=product)
        page.assert_awaited_once_with(database, apply=False, after=0)
        database.close.assert_awaited_once()


class RuntimeDependencies(unittest.TestCase):
    def test_frozen_installation_passes_without_reading_source_manifest(self):
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            if path.name == "pyproject.toml":
                raise AssertionError("Runtime validation must use installed metadata.")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_text):
            result = product_deployment.check_runtime_dependencies()
        self.assertEqual(set(result), {"pydantic-ai", "pydantic-ai-harness", "openai"})

    def test_missing_ambiguous_and_mismatched_metadata_fail_closed(self):
        required = ["pydantic-ai[temporal]==2.65.0", "pydantic-ai-harness==0.65.0", "openai==3.45.0"]

        def check(requirements, changes=None):
            distributions = {
                "taskonaut-pydantic": [SimpleNamespace(requires=requirements)],
                "pydantic-ai": [SimpleNamespace(version="2.65.0")],
                "pydantic-ai-harness": [SimpleNamespace(version="0.65.0")],
                "openai": [SimpleNamespace(version="3.45.0")],
                "openai-agents": [],
            }
            distributions.update(changes or {})
            with patch.object(product_deployment.metadata, "distributions", side_effect=lambda *, name: distributions[name]), \
                 patch.object(product_deployment, "import_module"):
                return product_deployment.check_runtime_dependencies()

        self.assertEqual(len(check(required)), 3)
        for bad in (required[:-1], required + ["openai==3.45.0"],
                    required[:-1] + ["openai>=3.45.0"], required[:-1] + ["openai==3.*"],
                    required[:-1] + ["openai==3.45.0; python_version > '3'"],
                    required[:-1] + ["openai==3.45.0,!=3.44.0"]):
            with self.subTest(requirements=bad), self.assertRaises(product_deployment.ProductDeploymentError):
                check(bad)
        for changes in ({"openai": []}, {"openai": [SimpleNamespace(version="3.44.0")]},
                        {"openai": [SimpleNamespace(version="3.45.0"), SimpleNamespace(version="3.45.0")]},
                        {"openai-agents": [SimpleNamespace(version="1")]}, {"taskonaut-pydantic": []}):
            with self.subTest(changes=changes), self.assertRaises(product_deployment.ProductDeploymentError):
                check(required, changes)


def config(role: str, mode: str = "existing"):
    return SimpleNamespace(product_mode=mode, role=role)


class Dispatch(unittest.TestCase):
    def run_main(self, role, argv=(), environ=None, mode="existing"):
        plan = SimpleNamespace(run_worker=role == "worker", serve_api=role != "worker")
        with patch.dict(os.environ, environ or {}, clear=False), \
                patch.object(product_start, "load_product_config", return_value=config(role, mode)), \
                patch.object(product_start, "require_startable", return_value=plan), \
                patch.object(product_start, "check_runtime_dependencies", return_value={}), \
                patch.object(product_start, "serve_worker", new=AsyncMock()) as worker, \
                patch.object(product_start, "create_application", return_value=SimpleNamespace(state=SimpleNamespace())) as api, \
                patch.object(product_start, "_settings", return_value=SimpleNamespace(http_shutdown_seconds=1)), \
                patch("uvicorn.Server"):
            if "TASKONAUT_ROLE_CONTROL_SOCKET" not in (environ or {}):
                os.environ.pop("TASKONAUT_ROLE_CONTROL_SOCKET", None)
            product_start.main(["serve", *argv])
        return (worker if role == "worker" else api).call_args

    def socket_of(self, call):
        return call.kwargs.get("control_socket", call.args[1] if len(call.args) > 1 else None)

    def test_every_distributed_role_defaults_to_the_shared_socket(self):
        for role in ("api", "coordinator", "broker", "worker"):
            with self.subTest(role=role):
                self.assertEqual(self.socket_of(self.run_main(role)), Path(DEFAULT_SOCKET))

    def test_environment_override_disable_and_explicit_argument(self):
        self.assertEqual(self.socket_of(self.run_main("api", environ={"TASKONAUT_ROLE_CONTROL_SOCKET": "/run/x/c.sock"})),
                         Path("/run/x/c.sock"))
        self.assertIsNone(self.socket_of(self.run_main("worker", environ={"TASKONAUT_ROLE_CONTROL_SOCKET": ""})))
        self.assertEqual(self.socket_of(self.run_main("api", ("--control-socket", "/run/y/c.sock"))), Path("/run/y/c.sock"))

    def test_standalone_gets_no_default(self):
        self.assertIsNone(self.socket_of(self.run_main("standalone", mode="standalone")))
        self.assertEqual(configured_socket({}), Path(DEFAULT_SOCKET))


class WorkerRoleControl(unittest.IsolatedAsyncioTestCase):
    def stubs(self, events, lifecycle_ready):
        quiescence = SimpleNamespace(
            check_owner=AsyncMock(), begin=lambda *_: None, identity=lambda: IDENTITY,
            status=AsyncMock(return_value={"identity": IDENTITY}),
        )
        life = SimpleNamespace(quiescence=quiescence, retire=None, failed=False)

        @asynccontextmanager
        async def lifespan():
            events.append("lifecycle_started")
            await lifecycle_ready(life)
            yield
            events.append("lifecycle_drained")

        life.lifespan = lifespan
        runtime = SimpleNamespace(
            settings=SimpleNamespace(validate_worker=lambda **_: None), product_inference=None,
            start=AsyncMock(), close=AsyncMock(),
        )
        return life, runtime

    async def serve(self, path, events, ready):
        life, runtime = self.stubs(events, ready)
        plan = SimpleNamespace(run_worker=True, serve_api=False)
        with patch.object(product_start, "require_startable", return_value=plan), \
                patch.object(product_start, "check_runtime_dependencies", return_value={}), \
                patch.object(product_start, "verify_product_schema"), \
                patch.object(product_start, "_runtime", return_value=runtime), \
                patch("taskonaut.product_lifecycle.ProductRoleLifecycle", return_value=life):
            await product_start.serve_worker(config("worker"), path)

    async def test_real_socket_answers_status_before_and_until_lifecycle_work(self):
        events = []
        with tempfile.TemporaryDirectory(prefix="rc") as directory:
            os.chmod(directory, 0o700)
            path = Path(directory) / "control.sock"

            async def ready(life):
                node = path.lstat()
                self.assertEqual(node.st_mode & 0o777, 0o600)
                self.assertEqual(node.st_uid, os.geteuid())
                reply = await request(path, {"command": "status"})
                self.assertEqual(reply, {"ok": True, "identity": IDENTITY})
                life.retire()

            await self.serve(path, events, ready)
            self.assertEqual(events, ["lifecycle_started", "lifecycle_drained"])
            self.assertFalse(path.exists())

    async def test_unsafe_directory_stops_before_any_work(self):
        events = []
        with tempfile.TemporaryDirectory(prefix="rc") as directory:
            os.chmod(directory, 0o755)
            with self.assertRaisesRegex(ValueError, "owner-only directory"):
                await self.serve(Path(directory) / "control.sock", events, AsyncMock())
        self.assertEqual(events, [])

    async def test_relative_path_is_refused(self):
        with self.assertRaisesRegex(ValueError, "absolute path"):
            await self.serve(Path("control.sock"), [], AsyncMock())

    async def test_no_socket_when_disabled(self):
        events = []

        async def ready(life):
            life.retire()

        await self.serve(None, events, ready)
        self.assertEqual(events, ["lifecycle_started", "lifecycle_drained"])


if __name__ == "__main__":
    unittest.main()
