import base64
import http.client
import json
import os
import secrets
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from taskonaut.runner_auth import RunnerAuthority
from taskonaut.runner_contracts import RunnerIdentity
from taskonaut.runner_control import identity_digest
from taskonaut.runner_service import Runtime, make_server, require_journal


def identity():
    return RunnerIdentity(runner_id="test", scope={"actor_id": "actor", "workspace_key": "a" * 64},
                          image="test@sha256:" + "b" * 64, source_sha="c" * 40,
                          storage_id="store", helpers_sha256="d" * 64)


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        # CI's TMPDIR may be root-private; runner commands need a traversable
        # mount ancestry just like the provisioned project volume.
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Runtime(identity(), "shell", Path(self.tmp.name), Path(self.tmp.name))
        self.token = secrets.token_hex(32)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        public.pop("key_ops", None)
        public.update(kid="test", alg="RS256", use="sig")
        self.authority = RunnerAuthority("https://issuer.example", "system:serviceaccount:taskonaut:worker", {"keys": [public]})
        now = int(time.time())
        self.token = jwt.encode({"iss": self.authority.issuer, "sub": self.authority.subject,
                                 "aud": ["taskonaut-runner-control"], "iat": now, "nbf": now,
                                 "exp": now + 600}, key, algorithm="RS256", headers={"kid": "test"})
        self.server = make_server(self.runtime, self.authority, ("127.0.0.1", 0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body, headers=None, method="POST"):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    def test_auth_before_body_and_mode(self):
        self.assertEqual(self.request("/health", "not-json")[0], 401)
        headers = {"Authorization": "Bearer " + self.token, "X-Taskonaut-Runner-Identity": identity_digest(identity())}
        self.assertEqual(self.request("/health", "{}", headers)[0], 200)
        self.assertEqual(self.request("/health", "{}", {**headers, "Authorization": "Bearer incorrect"})[0], 401)
        self.assertEqual(self.request("/health", "{}", {**headers, "X-Taskonaut-Runner-Identity": "bad"})[0], 401)
        self.assertEqual(self.request("/desktop/stream/control", "", {}, "CONNECT")[0], 401)
        self.assertEqual(self.request("/desktop/stream/control", "", headers, "CONNECT")[0], 404)
        self.assertEqual(self.request("/command", json.dumps({"id": "1" * 32, "identity": identity().model_dump(), "mode": "desktop"}), headers)[0], 400)

    def test_private_workspace_cwd_and_argument_boundaries(self):
        os.chmod(self.tmp.name, 0o755)
        workspace = Path(self.tmp.name) / "private-projects"
        workspace.mkdir(mode=0o700)
        if os.geteuid() == 0:
            os.chown(workspace, 10000, 10000)
        self.assertEqual(workspace.stat().st_mode & 0o777, 0o700)
        self.runtime = Runtime(identity(), "shell", Path(self.tmp.name), workspace)
        original_popen = subprocess.Popen

        def popen(*args, **kwargs):
            self.assertNotIn("TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE", kwargs["env"])
            self.assertNotIn("RUNNER_TEST_BEARER", kwargs["env"])
            if os.geteuid() != 0:
                # Local rootless proof exercises real argv/cwd behavior, not UID transition.
                for key in ("user", "group", "extra_groups"):
                    kwargs.pop(key)
            return original_popen(*args, **kwargs)

        script = ("import json,os,sys; open('relative file','w').write('ok'); "
                  "print(json.dumps([os.getcwd(),os.getuid(),sys.argv[1:],open('relative file').read()]))")
        arguments = ["space arg", "--option", "a=b", "$(not-shell)", ""]
        request = {"id": "d" * 32, "identity": identity().model_dump(), "mode": "shell"}
        command = ["/usr/bin/python3", "-c", script, *arguments]
        with patch.dict(os.environ, {"RUNNER_TEST_BEARER": "synthetic-bearer"}), patch("taskonaut.runner_service.subprocess.Popen", side_effect=popen):
            self.runtime.dispatch("/command", {**request, "command": command, "timeout": 5})
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            result = self.runtime.dispatch("/command/read", request)
            if result["state"] == "done":
                break
            time.sleep(.01)
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["exit_code"], 0)
        cwd, uid, actual_arguments, content = json.loads(base64.b64decode(result["stdout"]))
        self.assertEqual(cwd, str(workspace))
        self.assertEqual(uid, 10000 if os.geteuid() == 0 else os.geteuid())
        self.assertEqual(actual_arguments, arguments)
        self.assertEqual(content, "ok")

        marker = Path(self.tmp.name) / "bash-env-executed"
        poison = Path(self.tmp.name) / "bash-env"
        poison.write_text(f"printf poisoned > {shlex.quote(str(marker))}\n")
        poison.chmod(0o644)
        create = ("import os,sys; "
                  "[(open(n,'w').write('#!/bin/sh\\nprintf \\\"%s\\\\n\\\" \\\"$@\\\"\\n'), "
                  "os.chmod(n,0o755)) for n in sys.argv[1:]]")
        options = {"user": 10000, "group": 10000, "extra_groups": ()} if os.geteuid() == 0 else {}
        subprocess.run(["/usr/bin/python3", "-c", create, str(workspace / "NAME=value"), str(workspace / "-leading")], cwd="/",
                       check=True, **options)
        for index, executable in enumerate(("NAME=value", "-leading")):
            job = str(index + 6) * 32
            call = {**request, "id": job}
            payload = {**call, "command": [executable, "$(touch should-not-exist); *", "a b"],
                       "env": {"PATH": ".:/usr/bin:/bin", "BASH_ENV": str(poison)}, "timeout": 5}
            with patch("taskonaut.runner_service.subprocess.Popen", side_effect=popen):
                self.runtime.dispatch("/command", payload)
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                result = self.runtime.dispatch("/command/read", call)
                if result["state"] == "done":
                    break
                time.sleep(.01)
            self.assertEqual(result["state"], "done")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(base64.b64decode(result["stdout"]), b"$(touch should-not-exist); *\na b\n")
            self.assertFalse(marker.exists())

    @unittest.skipUnless(os.geteuid() == 0, "UID transition and journal isolation require root supervisor")
    def test_real_command_timeout_and_stop(self):
        os.chmod(self.tmp.name, 0o755)
        auth = {"identity": identity().model_dump(), "mode": "shell"}
        for index, stop in enumerate((False, True)):
            job = str(index) * 32
            self.runtime.dispatch("/command", {**auth, "id": job, "command": ["/bin/sleep", "30"], "timeout": .1 if not stop else 30})
            if stop:
                self.runtime.dispatch("/command/stop", {**auth, "id": job})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                result = self.runtime.dispatch("/command/read", {**auth, "id": job})
                if result["state"] == "done":
                    break
                time.sleep(.01)
            self.assertEqual(result["state"], "done")
            self.assertEqual(result["timed_out"], not stop)

    @unittest.skipUnless(os.geteuid() == 0, "UID transition and journal isolation require root supervisor")
    def test_command_cannot_read_journal_or_supervisor_environ(self):
        os.chmod(self.tmp.name, 0o700)
        workspace = Path(self.tmp.name) / "workspace"
        workspace.mkdir(mode=0o755)
        os.chmod(self.tmp.name, 0o755)
        journal = Path(self.tmp.name) / "journal"
        journal.mkdir(mode=0o700)
        secret = journal / "secret"
        secret.write_text("private")
        self.runtime = Runtime(identity(), "shell", journal, workspace)
        auth = {"identity": identity().model_dump(), "mode": "shell", "id": "f" * 32}
        program = "import os,sys; paths=sys.argv[1:]; print(' '.join(str(os.access(p,os.R_OK)) for p in paths))"
        self.runtime.dispatch("/command", {**auth, "command": ["/usr/bin/python3", "-c", program, str(secret), f"/proc/{os.getpid()}/environ"]})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.runtime.dispatch("/command/read", auth)
            if result["state"] == "done":
                break
            time.sleep(.01)
        self.assertEqual(base64.b64decode(result["stdout"]), b"False False\n")

    def test_restart_uncertain(self):
        job = "e" * 32
        directory = Path(self.tmp.name) / "commands" / job
        directory.mkdir(parents=True)
        (directory / "receipt.json").write_text('{"state":"uncertain","fingerprint":"x"}')
        (directory / "stdout").touch()
        (directory / "stderr").touch()
        result = self.runtime.dispatch("/command/read", {"id": job, "identity": identity().model_dump(), "mode": "shell"})
        self.assertEqual(result["state"], "uncertain")

    @unittest.skipUnless(os.geteuid() == 0, "Storage admission requires root-owned journal evidence")
    def test_storage_marker_requires_exact_bound_identity(self):
        root = Path(self.tmp.name) / "bound-journal"
        root.mkdir(mode=0o700)
        marker = root / "storage-id"
        marker.write_bytes(b"store\n")
        marker.chmod(0o600)
        require_journal(root, "store")
        for value in (b"store", b"store\n\n", b" store\n", b"store \n", b"other\n"):
            with self.subTest(marker=value):
                marker.write_bytes(value)
                with self.assertRaisesRegex(PermissionError, "storage identity mismatch"):
                    require_journal(root, "store")

    def test_uncertain_group_cleanup_blocks_new_dispatch(self):
        from types import SimpleNamespace

        self.runtime.processes["8" * 32] = SimpleNamespace(poll=lambda: 0)
        with self.assertRaisesRegex(RuntimeError, "busy"):
            self.runtime.dispatch("/command", {
                "id": "9" * 32, "identity": identity().model_dump(), "mode": "shell", "command": ["true"],
            })

    def test_thread_start_failures_terminate_owned_command(self):
        # Root exercises the real UID transition; rootless runs the same group
        # and supervision behavior without changing UID.
        os.chmod(self.tmp.name, 0o755)
        workspace = Path(self.tmp.name) / "projects"
        workspace.mkdir(mode=0o700)
        if os.geteuid() == 0:
            os.chown(workspace, 10000, 10000)
        original_start = threading.Thread.start
        original_popen = subprocess.Popen
        for index, failure in enumerate(("monitor", "stdout", "stderr")):
            with self.subTest(failure=failure):
                root = Path(self.tmp.name) / failure
                root.mkdir(mode=0o700)
                runtime = Runtime(identity(), "shell", root, workspace)
                started = []
                pidfile = workspace / f"foreground-{failure}"

                def spawn(*args, captured=started, child_pidfile=pidfile, **kwargs):
                    if os.geteuid() != 0:
                        for key in ("user", "group", "extra_groups"):
                            kwargs.pop(key)
                    process = original_popen(*args, **kwargs)
                    captured.append(process)
                    deadline = time.monotonic() + 3
                    while not child_pidfile.exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    return process

                def start(thread, boundary=failure):
                    target = thread._target
                    if boundary == "monitor" and getattr(target, "__name__", "") == "_wait":
                        raise RuntimeError("simulated thread exhaustion")
                    if getattr(target, "__name__", "") == "collect" and thread._args[0] == boundary:
                        raise RuntimeError("simulated thread exhaustion")
                    return original_start(thread)

                job = str(index + 1) * 32
                request = {"id": job, "identity": identity().model_dump(), "mode": "shell"}
                script = ("import subprocess,time; from pathlib import Path; "
                          "p=subprocess.Popen(['/bin/sleep','30']); "
                          f"pending=Path({str(pidfile.with_suffix('.tmp'))!r}); "
                          "pending.write_text(str(p.pid)); "
                          f"pending.replace({str(pidfile)!r}); p.wait()")
                command = ["/usr/bin/python3", "-c", script]
                with (patch("taskonaut.runner_service.subprocess.Popen", side_effect=spawn),
                      patch.object(threading.Thread, "start", start),
                      patch.object(threading, "excepthook")):
                    if failure == "monitor":
                        with self.assertRaises(RuntimeError):
                            runtime.dispatch("/command", {**request, "command": command})
                    else:
                        runtime.dispatch("/command", {**request, "command": command})
                    deadline = time.monotonic() + 5
                    while job in runtime.monitoring and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertNotIn(job, runtime.monitoring)
                    self.assertTrue(pidfile.exists())
                    self.assertIsNotNone(started[0].returncode)
                    self.assert_process_stopped(int(pidfile.read_text()))
                    self.assertEqual(runtime.dispatch("/command/read", request)["state"], "uncertain")
                    with self.assertRaisesRegex(RuntimeError, "busy"):
                        runtime.dispatch("/command", {**request, "id": "e" * 32, "command": ["true"]})
                    with patch("taskonaut.runner_service.os.killpg") as killpg:
                        runtime.dispatch("/command/stop", request)
                        killpg.assert_not_called()

    def test_detached_pipe_abandoned_monitor_reports_uncertain(self):
        job = "b" * 32
        directory = Path(self.tmp.name) / "commands" / job
        directory.mkdir(parents=True)
        for name in ("stdout", "stderr"):
            (directory / name).touch()
        self.runtime._save(directory / "receipt.json", {"state": "uncertain", "fingerprint": "test"})
        pidfile = Path(self.tmp.name) / "detached-pid"
        child_script = ("import os,time; from pathlib import Path; "
                        f"pending=Path({str(pidfile.with_suffix('.tmp'))!r}); "
                        f"pending.write_text(str(os.getpid())); pending.replace({str(pidfile)!r}); "
                        "print('ready',flush=True); time.sleep(15)")
        script = ("import subprocess,time,os; "
                  f"subprocess.Popen(['/usr/bin/python3','-c',{child_script!r}],start_new_session=True); "
                  f"p={str(pidfile)!r}; "
                  "end=time.monotonic()+3; "
                  "exec('while not os.path.exists(p) and time.monotonic()<end:\\n time.sleep(.01)')")
        process = subprocess.Popen(["/usr/bin/python3", "-c", script], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.runtime.processes[job] = process
        self.runtime.monitoring.add(job)
        waiter = threading.Thread(target=self.runtime._wait, args=(job, process, directory, "test", 5))
        waiter.start()
        try:
            waiter.join(8)
            self.assertFalse(waiter.is_alive())
            self.assertTrue(pidfile.exists())
            request = {"id": job, "identity": identity().model_dump(), "mode": "shell"}
            result = self.runtime.dispatch("/command/read", {**request, "stdout": 2})
            self.assertEqual(result["state"], "uncertain")
            self.assertEqual(base64.b64decode(result["stdout"]), b"ady\n")
            with self.assertRaisesRegex(RuntimeError, "busy"):
                self.runtime.dispatch("/command", {**request, "id": "c" * 32, "command": ["true"]})
        finally:
            if pidfile.exists():
                try:
                    child = int(pidfile.read_text())
                    os.kill(child, signal.SIGKILL)
                    self.assert_process_stopped(child)
                except ProcessLookupError:
                    pass  # The bounded test child already exited.
            if process.poll() is None:
                process.kill()
                process.wait()
            waiter.join(5)

    def test_streams_before_completion_and_cleans_child_on_success(self):
        job = "a" * 32
        directory = Path(self.tmp.name) / "commands" / job
        directory.mkdir(parents=True)
        for name in ("stdout", "stderr"):
            (directory / name).touch()
        self.runtime._save(directory / "receipt.json", {"state": "uncertain", "fingerprint": "test"})
        script = ("import subprocess,sys,time; p=subprocess.Popen(['/bin/sleep','30']); "
                  "print(p.pid, flush=True); time.sleep(0.5)")
        process = subprocess.Popen(["/usr/bin/python3", "-c", script], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.runtime.processes[job] = process
        self.runtime.monitoring.add(job)
        waiter = threading.Thread(target=self.runtime._wait, args=(job, process, directory, "test", 5))
        waiter.start()
        self.addCleanup(waiter.join, 5)
        deadline = time.monotonic() + 3
        request = {"id": job, "identity": identity().model_dump(), "mode": "shell"}
        result = {}
        while time.monotonic() < deadline:
            result = self.runtime.dispatch("/command/read", request)
            if result["stdout"]:
                break
            time.sleep(.01)
        self.assertEqual(result["state"], "running")
        child = int(base64.b64decode(result["stdout"]).strip())
        waiter.join(5)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(self.runtime.dispatch("/command/read", request)["state"], "done")
        self.assert_process_stopped(child)

    def assert_process_stopped(self, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                return
            if state == "Z":
                return
            time.sleep(.01)
        self.fail("Foreground child survived group cleanup")

    def test_a_command_the_journal_never_held_is_answered_as_missing(self):
        headers = {"Authorization": "Bearer " + self.token,
                   "X-Taskonaut-Runner-Identity": identity_digest(identity())}
        body = {"id": "f" * 32, "identity": identity().model_dump(), "mode": "shell"}
        status, data = self.request("/command/read", json.dumps(body), headers)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data), {"error": "unknown command"})

    @unittest.skipUnless(os.geteuid() == 0, "Runner command UID transition requires root supervisor")
    def test_stop_kills_a_hanging_child_and_its_process_group(self):
        os.chmod(self.tmp.name, 0o755)
        workspace = Path(self.tmp.name) / "bounded-stop"
        workspace.mkdir(mode=0o700)
        os.chown(workspace, 10000, 10000)
        self.runtime = Runtime(identity(), "shell", Path(self.tmp.name), workspace)
        pidfile = workspace / "pids"
        script = ("import os,subprocess,time; from pathlib import Path; "
                  "child=subprocess.Popen(['/bin/sleep','30']); "
                  f"pending=Path({str(pidfile.with_suffix('.tmp'))!r}); "
                  "pending.write_text(f'{os.getpid()} {child.pid}'); "
                  f"pending.replace({str(pidfile)!r}); time.sleep(30)")
        request = {"id": "e" * 32, "identity": identity().model_dump(), "mode": "shell"}
        self.runtime.dispatch("/command", {**request, "command": ["/usr/bin/python3", "-c", script], "timeout": 60})
        deadline = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(pidfile.exists())
        leader, child = (int(value) for value in pidfile.read_text().split())
        self.runtime.dispatch("/command/stop", request)
        self.assert_process_stopped(leader)
        self.assert_process_stopped(child)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.runtime.dispatch("/command/read", request)
            if result["state"] == "done":
                break
            time.sleep(.01)
        self.assertEqual(result["state"], "done")
        self.assertNotEqual(result["exit_code"], 0)

