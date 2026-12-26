"""Tests for runner warm package caches and bounded localhost preview lifecycle."""

import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

from taskonaut.runner_service import (
    PREVIEW_MAX_PORT,
    PREVIEW_MIN_PORT,
    PreviewManager,
    _prepare_cache_env,
    _validate_preview_argv,
)


def _free_preview_port() -> int:
    for port in range(PREVIEW_MIN_PORT, PREVIEW_MAX_PORT + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise AssertionError("No free preview port found in 10000..19999")


class RunnerWarmCacheTests(unittest.TestCase):
    def test_injects_cache_env_and_creates_subdirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            cache.mkdir(mode=0o777)
            os.chmod(cache, 0o777)
            env = _prepare_cache_env(cache)
            self.assertEqual(env["UV_CACHE_DIR"], str(cache / "uv"))
            self.assertEqual(env["PIP_CACHE_DIR"], str(cache / "pip"))
            self.assertEqual(env["npm_config_cache"], str(cache / "npm"))
            self.assertEqual(env["PNPM_STORE_DIR"], str(cache / "pnpm"))
            self.assertEqual(env["CARGO_HOME"], str(cache / "cargo"))
            self.assertEqual(env["UV_LINK_MODE"], "copy")
            for sub in ("uv", "pip", "npm", "pnpm", "cargo"):
                self.assertTrue((cache / sub).is_dir())

    def test_missing_or_symlink_cache_root_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope"
            self.assertEqual(_prepare_cache_env(missing), {})

            real = Path(tmp) / "real"
            real.mkdir(mode=0o777)
            link = Path(tmp) / "link"
            link.symlink_to(real)
            self.assertEqual(_prepare_cache_env(link), {})

    def test_skips_symlink_subdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            target = Path(tmp) / "outside"
            cache.mkdir(mode=0o777)
            os.chmod(cache, 0o777)
            target.mkdir(mode=0o777)
            (cache / "uv").symlink_to(target)
            env = _prepare_cache_env(cache)
            self.assertNotIn("UV_CACHE_DIR", env)
            self.assertEqual(env["PIP_CACHE_DIR"], str(cache / "pip"))


class RunnerPreviewManagerTests(unittest.TestCase):
    def test_rejects_invalid_port_ttl_and_non_loopback_bind(self):
        self.assertEqual((PREVIEW_MIN_PORT, PREVIEW_MAX_PORT), (10000, 19999))
        with tempfile.TemporaryDirectory() as tmp:
            manager = PreviewManager(Path(tmp), cache_root=Path(tmp) / "none", drop_privileges=False)
            for forbidden_port in (80, 5900, 5901, 8080, 9222, 9999, 20000, 70000):
                with self.subTest(port=forbidden_port), self.assertRaises(ValueError):
                    manager.start({"command": [sys.executable, "-c", "pass"], "port": forbidden_port})
            with self.assertRaises(ValueError):
                manager.start({"command": [sys.executable, "-c", "pass"], "port": PREVIEW_MIN_PORT, "ttl_seconds": 99999})
            with self.assertRaises(ValueError):
                _validate_preview_argv(["python3", "-m", "http.server", "--bind", "0.0.0.0"])
            with self.assertRaises(ValueError):
                _validate_preview_argv(["vite", "--host=0.0.0.0"])
            with self.assertRaises(ValueError):
                _validate_preview_argv(["server", "::"])

    def test_rejects_occupied_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = PreviewManager(Path(tmp), cache_root=Path(tmp) / "none", drop_privileges=False)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen(1)
                port = _free_preview_port()
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
                    holder.bind(("127.0.0.1", port))
                    holder.listen(1)
                    with self.assertRaisesRegex(RuntimeError, "unavailable"):
                        manager.start({"command": [sys.executable, "-c", "pass"], "port": port})

    def test_start_single_instance_stop_and_ttl_reap(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = PreviewManager(Path(tmp), cache_root=Path(tmp) / "none", drop_privileges=False)
            port = _free_preview_port()

            started = manager.start(
                {
                    "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                    "port": port,
                    "ttl_seconds": 10,
                }
            )
            self.assertEqual(started["state"], "running")
            self.assertEqual(started["host"], "127.0.0.1")
            self.assertEqual(started["port"], port)
            self.assertEqual(started["url"], f"http://127.0.0.1:{port}")
            proc = manager.process
            assert proc is not None
            try:
                with self.assertRaises(RuntimeError):
                    manager.start({"command": [sys.executable, "-c", "pass"], "port": port})
                wrong_stop = manager.stop("wrong-id")
                self.assertFalse(wrong_stop["stopped"])
                stopped = manager.stop(started["preview_id"])
                self.assertTrue(stopped["stopped"])
                self.assertIsNotNone(proc.poll())
            finally:
                manager.stop()

            # Verify TTL auto-reap terminates the guest process.
            reaped = manager.start(
                {
                    "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                    "port": port,
                    "ttl_seconds": 1,
                }
            )
            reaped_proc = manager.process
            assert reaped_proc is not None
            deadline = time.monotonic() + 3.0
            while reaped_proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(reaped_proc.poll(), f"preview {reaped['preview_id']} was not reaped")
            self.assertIsNone(manager.process)
