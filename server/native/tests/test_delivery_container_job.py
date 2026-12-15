import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tarfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MODULE = Path(__file__).resolve().parents[2] / "deploy/docker/checks/container_job.py"
spec = importlib.util.spec_from_file_location("container_job", MODULE)
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)
IMAGE = os.environ.get("DELIVERY_CHECK_IMAGE")


def manifest(content):
    blob = hashlib.sha1(f"blob {len(content)}\0".encode() + content, usedforsecurity=False).hexdigest()
    return hashlib.sha256(json.dumps({"a": ["100644", blob]}).encode()).hexdigest()


def archive(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return output.getvalue()


@unittest.skipUnless(IMAGE, "set DELIVERY_CHECK_IMAGE to a local Python image ID")
class DockerJobTests(unittest.TestCase):
    def run_job(self, checks, *, data=None, actions=None, timeout=15, cancel=None):
        events = []
        result = job.run_job(IMAGE, data or archive([("root/a", b"before")]),
                             actions or [], checks, timeout, cancel or threading.Event(),
                             lambda *event: events.append(event), tree_sha256=manifest(b"before"), oid_length=40)
        return result, events

    def containers(self):
        output = subprocess.check_output(
            ["docker", "ps", "-aq", "--filter", "name=delivery-check-"], text=True
        )
        return set(output.split())

    def test_isolation_actions_status_and_cleanup(self):
        before = self.containers()
        script = (
            "import os,pathlib,socket;"
            "assert os.getuid()==65532;"
            "assert pathlib.Path('a').read_text()=='after';"
            "assert pathlib.Path('b').read_text()=='created';"
            "assert not pathlib.Path('/var/run/docker.sock').exists();"
            "assert not os.access('/',os.W_OK);"
            "assert len(socket.if_nameindex())==1"
        )
        result, events = self.run_job(
            [("isolation", ["python3", "-c", script]), ("failure", ["python3", "-c", "raise SystemExit(7)"])],
            actions=[{"action": "update", "file_path": "a", "content": "after"},
                     {"action": "create", "file_path": "b", "content": "created"}],
        )
        self.assertEqual(result, "failed")
        self.assertEqual(events, [("isolation", "running"), ("isolation", "passed"),
                                  ("failure", "running"), ("failure", "failed")])
        self.assertEqual(self.containers(), before)

    def test_rejects_archive_escape_and_missing_update(self):
        self.assertEqual(self.run_job([], data=archive([("root/../escape", b"x")]))[0], "failed")
        self.assertEqual(self.run_job([], actions=[{"action": "update", "file_path": "missing", "content": "x"}])[0], "failed")

    def test_rejects_export_with_missing_or_substituted_files_before_commands(self):
        for entries in [[("root/b", b"before")], [("root/a", b"after")], [("root/a", b"before"), ("root/b", b"x")]]:
            self.assertEqual(self.run_job([("test", ["true"])], data=archive(entries)), ("failed", []))

    def test_command_output_cannot_forge_success(self):
        result, events = self.run_job([("forge", ["python3", "-c",
            "import os; os.write(1,b'passed\\n'); raise SystemExit(1)"])])
        self.assertEqual(result, "failed")
        self.assertEqual(events, [("forge", "running"), ("forge", "failed")])

    def test_each_check_gets_the_proposed_tree(self):
        result, events = self.run_job(
            [("build", ["python3", "-c",
                        "from pathlib import Path; Path('a').write_text('build output')"]),
             ("verify", ["python3", "-c",
                         "from pathlib import Path; assert Path('a').read_text() == 'proposed'"])],
            actions=[{"action": "update", "file_path": "a", "content": "proposed"}],
        )
        self.assertEqual(result, "passed")
        self.assertEqual(events, [("build", "running"), ("build", "passed"),
                                  ("verify", "running"), ("verify", "passed")])

    def test_timeout_cancel_and_concurrency(self):
        before = self.containers()
        cancel = threading.Event()
        started = threading.Event()
        def canceled():
            return job.run_job(IMAGE, archive([("root/a", b"x")]), [],
                               [("wait", ["python3", "-c", "import time; time.sleep(60)"])],
                               15, cancel, lambda *_: started.set(), tree_sha256=manifest(b"x"), oid_length=40)
        with ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(canceled)
            other = pool.submit(self.run_job, [("ok", ["python3", "-c", "pass"])])
            self.assertTrue(started.wait(10))
            cancel.set()
            self.assertEqual(running.result(), "canceled")
            self.assertEqual(other.result()[0], "passed")
        self.assertEqual(self.run_job([("wait", ["python3", "-c", "import time; time.sleep(60)"])],
                                      timeout=2)[0], "timeout")
        self.assertEqual(self.containers(), before)

    def test_controller_death_removes_running_container(self):
        before = self.containers()
        script = """
import importlib.util, io, os, tarfile, threading
spec = importlib.util.spec_from_file_location('job', os.environ['JOB_MODULE'])
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode='w:gz') as tar:
    info = tarfile.TarInfo('root/a')
    info.size = 1
    tar.addfile(info, io.BytesIO(b'x'))
job.run_job(os.environ['DELIVERY_CHECK_IMAGE'], buf.getvalue(), [],
            [('wait', ['python3', '-c', 'import time; time.sleep(60)'])],
            90, threading.Event(), lambda *args: print('started', flush=True),
            tree_sha256=os.environ['TREE_DIGEST'], oid_length=40)
"""
        child = subprocess.Popen(
            ["python3", "-c", script], stdout=subprocess.PIPE,
            env={**os.environ, "JOB_MODULE": str(MODULE), "TREE_DIGEST": manifest(b"x")}, text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "started")
            child.kill()
            child.wait(timeout=5)
            deadline = time.monotonic() + 10
            while self.containers() != before and time.monotonic() < deadline:
                threading.Event().wait(0.1)
            self.assertEqual(self.containers(), before)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            child.stdout.close()


if __name__ == "__main__":
    unittest.main()
