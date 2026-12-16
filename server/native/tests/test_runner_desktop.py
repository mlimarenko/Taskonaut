import errno
import importlib.util
import io
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from taskonaut.runner_contracts import (
    PreparedDesktopSlot,
    PreparedRunnerSlot,
    RunnerDesktopStartRequest,
    RunnerScope,
)
from taskonaut.runner_preparation import _create, _encoded, prepare
from taskonaut.runner_service import (
    DesktopLifecycle,
    SlotRuntime,
    prepare_desktop_runtime,
    require_private_pid1,
    shutdown_desktop,
)


class Guest:
    def __init__(self, home, create, *, fail=False):
        profile = home / ".taskonaut-browser"
        if create:
            profile.mkdir(mode=0o700)
            os.chown(profile, 10000, 10000)
        info = profile.stat()
        reader, self.writer = os.pipe()
        self.stdout = os.fdopen(reader, "rb", buffering=0)
        os.write(self.writer, f"PROFILE {info.st_dev} {info.st_ino}\n".encode())
        self.stdin = self.Input(self, fail)
        self.pid = -1

    class Input(io.BytesIO):
        def __init__(self, guest, fail):
            super().__init__()
            self.guest, self.fail = guest, fail

        def flush(self):
            os.write(self.guest.writer, b"FAILED\n" if self.fail else b"READY\n")

    def poll(self):
        return None

    def dispose(self):
        os.close(self.writer)
        self.stdout.close()


@unittest.skipUnless(os.geteuid() == 0, "prepared storage requires root")
class DesktopTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        os.chmod(self.temp.name, 0o755)
        self.paths = [Path(self.temp.name) / name for name in ("projects", "home", "journal", "downloads", "dh", "dj")]
        for index, path in enumerate(self.paths):
            path.mkdir(mode=0o700)
            if index not in (2, 5):
                os.chown(path, 10000, 10000)
        self.slot = PreparedRunnerSlot(runner_id="slot", image="image@sha256:" + "a" * 64,
            source_sha="b" * 40, storage_id="storage", helpers_sha256="c" * 64,
            shell_url="http://shell.example", projects_id="projects", home_id="home", journal_id="journal",
            downloads_id="downloads", desktop=PreparedDesktopSlot(url="http://desktop.example", home_id="dh", journal_id="dj"))
        prepare(self.slot, *self.paths)
        self.identity = self.slot.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
        self.request = RunnerDesktopStartRequest(identity=self.identity, start_id="start-1")
        self.guests = []
        self.starts = []
        self.lifecycle = DesktopLifecycle(self.slot, self.paths[5], self.paths[4], launcher=self.launch)
        self.addCleanup(self.lifecycle.release)

    def launch(self, create):
        self.starts.append(create)
        guest = Guest(self.paths[4], create)
        self.guests.append(guest)
        self.addCleanup(guest.dispose)
        return guest

    def test_virgin_start_retry_concurrency_and_restart(self):
        self.assertEqual(self.lifecycle.observe().status, "stopped")
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.lifecycle.start(self.request).status)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, ["ready", "ready"])
        self.assertEqual(self.starts, [True])
        self.lifecycle.release()
        restarted = DesktopLifecycle(self.slot, self.paths[5], self.paths[4], launcher=self.launch)
        self.addCleanup(restarted.release)
        self.assertEqual(restarted.observe().status, "uncertain")
        self.assertEqual(restarted.start(self.request).status, "uncertain")
        self.assertEqual(self.starts, [True])
        with self.assertRaises(PermissionError):
            restarted.start(self.request.model_copy(update={"start_id": "another"}))

    def test_unreceipted_and_nonvirgin_profile_are_refused(self):
        profile = self.paths[4] / ".taskonaut-browser"
        profile.mkdir()
        with self.assertRaises(PermissionError):
            self.lifecycle.start(self.request)
        profile.rmdir()
        (self.paths[4] / "other").touch()
        with self.assertRaises(PermissionError):
            self.lifecycle.start(self.request)
        self.assertFalse(self.starts)

    def test_receipted_profile_without_prior_start_is_not_adopted(self):
        profile = self.paths[4] / ".taskonaut-browser"
        profile.mkdir(mode=0o700)
        os.chown(profile, 10000, 10000)
        _create(self.paths[5] / "desktop-profile.json", _encoded(self.lifecycle._profile_receipt(self.identity)))
        with self.assertRaises(PermissionError):
            self.lifecycle.start(self.request)
        self.assertFalse(self.starts)

    def test_failed_start_remains_uncertain(self):
        def fail(create):
            guest = Guest(self.paths[4], create, fail=True)
            self.addCleanup(guest.dispose)
            return guest
        self.lifecycle.launcher = fail
        with (patch.object(self.lifecycle, "close", side_effect=lambda: setattr(self.lifecycle, "process", None)),
              self.assertRaises(RuntimeError)):
            self.lifecycle.start(self.request)
        self.assertEqual(self.lifecycle.observe().status, "uncertain")
        self.assertEqual(self.lifecycle.start(self.request).status, "uncertain")

    def test_exhaustion_during_profile_receipt_fences_start(self):
        def create(path, data):
            if path.name == "desktop-profile.json":
                raise OSError(errno.ENOSPC, "storage full")
            return _create(path, data)
        with (patch("taskonaut.runner_service._create", side_effect=create),
              patch.object(self.lifecycle, "close", side_effect=lambda: setattr(self.lifecycle, "process", None)),
              self.assertRaises(OSError)):
            self.lifecycle.start(self.request)
        self.assertEqual(self.lifecycle.observe().status, "uncertain")
        self.assertEqual(self.lifecycle.start(self.request).status, "uncertain")
        self.assertEqual(self.starts, [True])

    def test_assignment_and_identity_precede_start(self):
        self.lifecycle.release()
        runtime = SlotRuntime(self.slot, self.paths[5], self.paths[0], self.paths[4], self.paths[3], mode="desktop")
        self.addCleanup(runtime.desktop.release)
        runtime.desktop.launcher = self.launch
        with self.assertRaises(PermissionError):
            runtime.dispatch("/desktop/start", self.request.model_dump())
        body = {"slot": self.slot.model_dump(), "reservation_id": "e" * 64, "identity": self.identity.model_dump()}
        runtime.dispatch("/assignment", body)
        other = self.slot.identity_for(RunnerScope(actor_id="other", workspace_key="d" * 64)).identity
        with self.assertRaises(PermissionError):
            runtime.dispatch("/desktop/start", {"identity": other.model_dump(), "start_id": "start-1"})
        self.assertFalse(self.starts)
        self.assertEqual(runtime.dispatch("/desktop/start", self.request.model_dump())["status"], "ready")

    def test_clean_stop_permits_only_new_id_and_preserves_old_observation(self):
        self.lifecycle.release()
        runtime = SlotRuntime(self.slot, self.paths[5], self.paths[0], self.paths[4], self.paths[3], mode="desktop")
        runtime.desktop.launcher = self.launch
        body = {"slot": self.slot.model_dump(), "reservation_id": "e" * 64, "identity": self.identity.model_dump()}
        runtime.dispatch("/assignment", body)
        self.assertEqual(runtime.dispatch("/desktop/start", self.request.model_dump())["status"], "ready")
        server = Mock()
        with patch("taskonaut.runner_service.fence_private_namespace") as fence:
            shutdown_desktop(runtime, server)
        fence.assert_called_once()
        server.server_close.assert_called_once()
        with self.assertRaises(PermissionError):
            runtime.dispatch("/desktop/start", self.request.model_dump())
        self.assertEqual(runtime.desktop.observe("start-1").status, "stopped")
        runtime.desktop.release()
        restarted = SlotRuntime(self.slot, self.paths[5], self.paths[0], self.paths[4], self.paths[3], mode="desktop")
        self.addCleanup(restarted.desktop.release)
        def launch_after_invalidation(create):
            self.assertTrue((self.paths[5] / "desktop-launch.pending").exists())
            self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())
            return self.launch(create)
        restarted.desktop.launcher = launch_after_invalidation
        self.assertEqual(restarted.dispatch("/desktop/start", self.request.model_dump())["status"], "stopped")
        second = self.request.model_copy(update={"start_id": "start-2"})
        self.assertEqual(restarted.dispatch("/desktop/start", second.model_dump())["status"], "ready")
        self.assertEqual(self.starts, [True, False])
        self.assertEqual(restarted.dispatch("/desktop/read", self.request.model_dump())["status"], "stopped")
        self.assertEqual(restarted.dispatch("/desktop/start", self.request.model_dump())["status"], "stopped")
        self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())

    def test_failed_fence_cannot_stamp_clean_stop(self):
        self.lifecycle.release()
        runtime = SlotRuntime(self.slot, self.paths[5], self.paths[0], self.paths[4], self.paths[3], mode="desktop")
        self.addCleanup(runtime.desktop.release)
        runtime.desktop.launcher = self.launch
        body = {"slot": self.slot.model_dump(), "reservation_id": "e" * 64, "identity": self.identity.model_dump()}
        runtime.dispatch("/assignment", body)
        runtime.dispatch("/desktop/start", self.request.model_dump())
        with (patch("taskonaut.runner_service.fence_private_namespace", side_effect=TimeoutError),
              self.assertRaises(TimeoutError)):
            shutdown_desktop(runtime, Mock())
        self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())
        runtime.desktop.process = None
        self.assertEqual(runtime.desktop.observe().status, "uncertain")

    def _assert_drain_cancels_start(self, phase):
        self.lifecycle.release()
        runtime = SlotRuntime(self.slot, self.paths[5], self.paths[0], self.paths[4], self.paths[3], mode="desktop")
        self.addCleanup(runtime.desktop.release)
        body = {"slot": self.slot.model_dump(), "reservation_id": "e" * 64, "identity": self.identity.model_dump()}
        runtime.dispatch("/assignment", body)
        waiting = threading.Event()
        queued = threading.Event()
        fenced = threading.Event()
        failures = []

        def launch(create):
            guest = self.launch(create)
            if phase == "profile":
                os.read(guest.stdout.fileno(), 128)
                waiting.set()
            else:
                guest.stdin.flush = waiting.set
            return guest

        runtime.desktop.launcher = launch

        def start(request, *, notify=None):
            if notify is not None:
                notify.set()
            try:
                runtime.dispatch("/desktop/start", request.model_dump())
            except (RuntimeError, PermissionError) as exc:
                failures.append(exc)

        first = threading.Thread(target=start, args=(self.request,), daemon=True)
        first.start()
        self.assertTrue(waiting.wait(2), "startup did not reach the withheld phase")
        second = threading.Thread(target=start, args=(self.request.model_copy(update={"start_id": "queued"}),),
                                  kwargs={"notify": queued}, daemon=True)
        second.start()
        self.assertTrue(queued.wait(2))

        def fence(wait):
            fenced.set()
            wait()

        with (patch("taskonaut.runner_service.fence_private_namespace", side_effect=fence),
              patch("taskonaut.runner_service.os.kill", side_effect=AssertionError("real signal forbidden")),
              patch("taskonaut.runner_service.os.killpg", side_effect=AssertionError("real signal forbidden")),
              patch("taskonaut.runner_service.os.waitpid", side_effect=AssertionError("real reap forbidden")),
              patch("taskonaut.runner_service.Runtime._group_running", side_effect=AssertionError("real process scan forbidden"))):
            stopping = threading.Thread(target=shutdown_desktop, args=(runtime, Mock()), daemon=True)
            stopping.start()
            self.assertTrue(fenced.wait(2), "drain did not reach the synthetic namespace fence promptly")
            stopping.join(2)
            first.join(2)
            second.join(2)
            self.assertFalse(stopping.is_alive())
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
        self.assertEqual(len(failures), 2)
        self.assertEqual(self.starts, [True])
        self.assertEqual(self.guests[-1].stdin.getvalue(), b"" if phase == "profile" else b"START\n")
        self.assertTrue((self.paths[5] / "desktop-launch.pending").exists())
        self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())
        self.assertEqual(runtime.desktop.observe(self.request.start_id).status, "uncertain")

    def test_drain_interrupts_profile_acceptance(self):
        self._assert_drain_cancels_start("profile")

    def test_drain_interrupts_ready_wait(self):
        self._assert_drain_cancels_start("ready")

    def test_command_monitor_timeout_cannot_stamp_clean_stop(self):
        self.lifecycle.release()
        runtime = SlotRuntime(self.slot, self.paths[5], self.paths[0], self.paths[4], self.paths[3], mode="desktop")
        self.addCleanup(runtime.desktop.release)
        body = {"slot": self.slot.model_dump(), "reservation_id": "e" * 64, "identity": self.identity.model_dump()}
        runtime.dispatch("/assignment", body)
        runtime.runtime.monitoring.add("running")
        with (patch("taskonaut.runner_service.fence_private_namespace", side_effect=lambda wait: wait()),
              patch("taskonaut.runner_service.time.monotonic", side_effect=[0, 6]),
              self.assertRaises(TimeoutError)):
            shutdown_desktop(runtime, Mock())
        self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())

    def test_supervisor_journal_lock_is_exclusive(self):
        with self.assertRaises(BlockingIOError):
            DesktopLifecycle(self.slot, self.paths[5], self.paths[4], launcher=self.launch)

    def test_runtime_directory_survives_clean_generations(self):
        root = Path(self.temp.name) / "runtime"
        root.mkdir()
        xdg = root / "taskonaut-xdg"
        xdg.mkdir(mode=0o700)
        os.chown(xdg, 10000, 10000)
        retained = xdg / "keep"
        retained.write_text("retained")
        unrelated = root / "unrelated"
        unrelated.write_text("untouched")
        x11 = root / ".X11-unix"
        x11.mkdir()
        x11.chmod(0o1777)
        for _ in range(2):
            for path in (root / "taskonaut-dbus", x11 / "X99"):
                with socket.socket(socket.AF_UNIX) as endpoint:
                    endpoint.bind(str(path))
                os.chown(path, 10000, 10000)
                path.chmod(0o700)
            lock = root / ".X99-lock"
            lock.write_text("     1234\n")
            os.chown(lock, 10000, 10000)
            lock.chmod(0o444)
            prepare_desktop_runtime(root, resume=True)
            self.assertFalse((root / "taskonaut-dbus").exists())
            self.assertFalse((x11 / "X99").exists())
            self.assertFalse(lock.exists())
            self.assertEqual(retained.read_text(), "retained")
            self.assertEqual(unrelated.read_text(), "untouched")

    def test_unsafe_runtime_entries_are_refused_without_removal(self):
        for case in ("xdg-symlink", "xdg-mode", "x11-symlink", "x11-mode", "socket-symlink", "socket-owner", "socket-mode",
                     "lock-type", "virgin-socket"):
            with self.subTest(case=case):
                root = Path(self.temp.name) / case
                root.mkdir()
                xdg = root / "taskonaut-xdg"
                if case == "xdg-symlink":
                    xdg.symlink_to(self.paths[4])
                else:
                    xdg.mkdir(mode=0o700)
                    os.chown(xdg, 10000, 10000)
                    if case == "xdg-mode":
                        xdg.chmod(0o755)
                endpoint = root / "taskonaut-dbus"
                if case == "x11-symlink":
                    (root / ".X11-unix").symlink_to(self.paths[4])
                elif case == "x11-mode":
                    (root / ".X11-unix").mkdir(mode=0o700)
                if case == "socket-symlink":
                    endpoint.symlink_to(self.paths[4])
                elif case in {"socket-owner", "socket-mode", "lock-type", "virgin-socket"}:
                    with socket.socket(socket.AF_UNIX) as service:
                        service.bind(str(endpoint))
                    if case != "socket-owner":
                        os.chown(endpoint, 10000, 10000)
                    endpoint.chmod(0o600 if case == "socket-mode" else 0o700)
                if case == "lock-type":
                    (root / ".X99-lock").mkdir()
                    os.chown(root / ".X99-lock", 10000, 10000)
                with self.assertRaises(PermissionError):
                    prepare_desktop_runtime(root, resume=case != "virgin-socket")
                if case in {"socket-symlink", "socket-owner", "socket-mode", "lock-type", "virgin-socket"}:
                    self.assertTrue(os.path.lexists(endpoint))

    def test_pid1_guard_rejects_host_and_mismatched_proc(self):
        with (patch("taskonaut.runner_service.os.getpid", return_value=1),
              patch("taskonaut.runner_service.os.readlink", return_value="1") as link,
              patch("taskonaut.runner_service.os.stat", return_value=Mock(st_ino=0xEFFFFFFC)) as info,
              patch("taskonaut.runner_service.os.kill") as kill):
            with self.assertRaises(PermissionError):
                require_private_pid1()
            info.return_value.st_ino = 123
            link.return_value = "20"
            with self.assertRaises(PermissionError):
                require_private_pid1()
            link.return_value = "1"
            require_private_pid1()
            kill.assert_not_called()

    def test_mismatched_clean_stop_does_not_authorize_new_start(self):
        self.lifecycle.start(self.request)
        self.lifecycle.process = None
        self.lifecycle.mark_clean(self.identity)
        self.lifecycle.mark_clean(self.identity)
        (self.paths[5] / "desktop-clean-stop.json").write_text("{}\n")
        self.assertEqual(self.lifecycle.observe().status, "uncertain")
        with self.assertRaises(PermissionError):
            self.lifecycle.start(self.request.model_copy(update={"start_id": "new"}))
        self.assertEqual(self.starts, [True])

    def test_interrupted_generation_advance_remains_fenced(self):
        self.lifecycle.start(self.request)
        self.lifecycle.process = None
        self.lifecycle.mark_clean(self.identity)
        second = self.request.model_copy(update={"start_id": "start-2"})

        def create(path, data):
            if path.name == "desktop-generation.next":
                raise OSError(errno.ENOSPC, "storage full")
            return _create(path, data)

        with patch("taskonaut.runner_service._create", side_effect=create), self.assertRaises(OSError):
            self.lifecycle.start(second)
        self.assertTrue((self.paths[5] / "desktop-launch.pending").exists())
        self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())
        with self.assertRaises(PermissionError):
            self.lifecycle.start(second)
        self.assertEqual(self.starts, [True])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux PR_SET_PDEATHSIG")
    def test_guest_survives_request_thread_exit_and_closes(self):
        import signal

        popen = subprocess.Popen
        owners = []
        children = []
        results = []
        failures = []
        # Exercise the production launcher and kernel parent-death signal without
        # starting Chromium or touching any installed desktop/profile.
        code = '''
import ctypes
import fcntl
import os
import signal
import sys
from pathlib import Path

assert (os.getuid(), os.getgid(), os.getgroups()) == (10000, 10000, [])
assert os.getpgrp() == os.getpid()
parent = os.getppid()
assert ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0) == 0
assert os.getppid() == parent
profile = Path(os.environ["HOME"]) / ".taskonaut-browser"
assert sys.argv[1:] == ["create"]
profile.mkdir(mode=0o700)
fd = os.open(profile, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
info = os.fstat(fd)
print(f"PROFILE {info.st_dev} {info.st_ino}", flush=True)
assert sys.stdin.buffer.readline(16) == b"START\\n"
print("READY", flush=True)
while True:
    signal.pause()
'''

        def launch(argv, **kwargs):
            owners.append(threading.current_thread())
            child = popen([*argv[:3], code, *argv[4:]], **kwargs)
            children.append(child)
            return child

        def start():
            try:
                results.append(self.lifecycle.start(self.request).status)
            except BaseException as exc:
                failures.append(exc)

        self.lifecycle.launcher = self.lifecycle._launch
        request = threading.Thread(target=start, daemon=True)
        try:
            with patch("taskonaut.runner_service.subprocess.Popen", side_effect=launch):
                request.start()
                request.join(10)
            self.assertFalse(request.is_alive(), "request did not finish")
            self.assertEqual(failures, [])
            self.assertEqual(results, ["ready"])
            self.assertEqual(len(children), 1)
            child = children[0]
            # A pre-fix guest receives SIGTERM when the request thread exits.
            with self.assertRaises(subprocess.TimeoutExpired):
                child.wait(timeout=.25)
            self.assertIsNot(owners[0], request)
            self.assertTrue(owners[0].is_alive())
            self.assertEqual(self.lifecycle.observe(self.request.start_id).status, "ready")
            self.assertEqual(self.lifecycle.start(self.request).status, "ready")
            self.assertEqual(len(children), 1)
            self.lifecycle.close()
            owners[0].join(2)
            self.assertFalse(owners[0].is_alive())
            self.assertEqual(child.returncode, -signal.SIGTERM)
            self.assertIsNone(self.lifecycle.process)
            # close alone must not certify a namespace-clean stop.
            self.assertEqual(self.lifecycle.observe(self.request.start_id).status, "uncertain")
            self.assertFalse((self.paths[5] / "desktop-clean-stop.json").exists())
            self.lifecycle.close()
            fd = os.open(self.paths[4] / ".taskonaut-browser", os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl = __import__("fcntl")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        finally:
            self.lifecycle.cancel_start.set()
            request.join(2)
            self.lifecycle.close()
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                child.stdin.close()
                child.stdout.close()
            for owner in owners:
                owner.join(2)

    def test_launcher_propagates_spawn_failure(self):
        with (patch("taskonaut.runner_service.subprocess.Popen", side_effect=OSError("spawn failed")),
              self.assertRaisesRegex(OSError, "spawn failed")):
            self.lifecycle._launch(True)

    def test_launcher_drops_identity_and_discards_logs(self):
        with patch("taskonaut.runner_service.subprocess.Popen") as popen:
            self.lifecycle._launch(True)
        kwargs = popen.call_args.kwargs
        self.assertEqual((kwargs["user"], kwargs["group"], kwargs["extra_groups"]), (10000, 10000, ()))
        self.assertEqual(kwargs["stderr"], -3)
        self.assertTrue(kwargs["start_new_session"])
        guest = subprocess.run([sys.executable, "-c", """
import os
assert (os.getuid(), os.getgid(), os.getgroups()) == (10000, 10000, [])
fields = dict(line.split()[:2] for line in open('/proc/self/status') if line.startswith(('CapEff:', 'CapPrm:', 'CapInh:', 'CapAmb:')))
assert len(fields) == 4 and all(int(value, 16) == 0 for value in fields.values())
"""], user=kwargs["user"], group=kwargs["group"], extra_groups=kwargs["extra_groups"],
            capture_output=True, check=False)
        self.assertEqual(guest.returncode, 0, guest.stderr.decode())

    def test_image_entrypoint_executes_supervisor_without_desktop_children(self):
        path = Path(__file__).resolve().parents[3] / "images" / "runner" / "start.py"
        spec = importlib.util.spec_from_file_location("runner_image_start", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with (patch.object(module.sys, "argv", ["start", "--mode", "desktop"]),
              patch.object(module, "admit") as admit,
              patch.object(module, "verify_metadata") as verify,
              patch.object(module.os, "execv") as execute):
            module.main()
        admit.assert_called_once_with("desktop")
        verify.assert_called_once()
        execute.assert_called_once()


if __name__ == "__main__":
    unittest.main()
