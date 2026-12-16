"""Installation-owned FIFO for offline delivery checks. Only the worker can submit."""

import json
import re
import select
import socketserver
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from container_job import run_job


def load_profiles(config):
    capacity = config["capacity"]
    if type(capacity) is not int or not 1 <= capacity <= 8:
        raise ValueError("Invalid check capacity")
    profiles = {}
    for profile in config["projects"]:
        key = (profile["origin"], profile["project_id"])
        image, timeout = profile["image"], profile["timeout"]
        checks = list(profile["checks"].items())
        if (key in profiles or not re.fullmatch(r"https://[^@?#\s]+", key[0])
                or not re.fullmatch(r"[1-9]\d{0,19}", key[1])
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
                or type(timeout) is not int or not 1 <= timeout <= 240
                or not 1 <= len(checks) <= 16):
            raise ValueError("Invalid project check profile")
        for name, argv in checks:
            if (not re.fullmatch(r"[\w ().-]{1,64}", name) or not isinstance(argv, list) or not argv
                    or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in argv)):
                raise ValueError("Expected named checks with fixed argument lists")
        profiles[key] = image, checks, timeout
    return capacity, profiles


class Pool:
    def __init__(self, config):
        self.capacity, self.profiles = load_profiles(config)
        self.workers = ThreadPoolExecutor(max_workers=self.capacity)
        self.admission = threading.BoundedSemaphore(self.capacity + 8)
        self.lock = threading.Lock()
        self.jobs = []
        self.available = 640 * 1024**2

    def reserve(self, size):
        # Account for the request, base64, JSON strings and encoded payload
        # before reading the body. Leave room for the service and Docker CLI.
        cost = size * 9 + 8 * 1024**2
        with self.lock:
            if cost > self.available:
                return 0
            self.available -= cost
            return cost

    def release(self, cost):
        with self.lock:
            self.available += cost
        self.admission.release()

    def finish(self, job, state):
        with self.lock:
            job["state"] = state
            for check in job["checks"]:
                if check["state"] == "running":
                    check["state"] = "failed"
            finished = [item for item in self.jobs if item["state"] not in ("queued", "running")]
            for old in finished[50:]:
                self.jobs.remove(old)

    def status(self):
        with self.lock:
            return json.dumps({"capacity": self.capacity, "jobs": self.jobs}).encode()

    def submit(self, meta, archive, cancel):
        session, project, sha = meta["session_id"], meta["project_id"], meta["base_sha"]
        if (not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session)
                or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)
                or not re.fullmatch(r"[0-9a-f]{64}", meta["tree_sha256"])
                or not isinstance(meta["actions"], list) or not 1 <= len(meta["actions"]) <= 20):
            raise ValueError("Invalid delivery")
        image, checks, timeout = self.profiles[meta["origin"], project]
        job = {"session_id": session, "project_id": project, "base_sha": sha, "state": "queued",
               "checks": [], "created_at": datetime.now(UTC).isoformat()}

        def progress(name, state):
            with self.lock:
                if state == "running":
                    job["checks"].append({"name": name, "state": state})
                else:
                    job["checks"][-1]["state"] = state

        def execute():
            with self.lock:
                job["state"] = "running"
            state = "failed"
            try:
                state = "canceled" if cancel.is_set() else run_job(
                    image, archive, meta["actions"], checks, timeout, cancel, progress,
                    tree_sha256=meta["tree_sha256"], oid_length=len(sha),
                )
            finally:
                self.finish(job, state)
            return job

        def canceled(future):
            nonlocal archive, meta
            if future.cancelled():
                # The executor retains the queued callable until a worker is free.
                archive, meta = b"", {}
                self.finish(job, "canceled")

        with self.lock:
            self.jobs.insert(0, job)
            future = self.workers.submit(execute)
        future.add_done_callback(canceled)
        return future


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass

    def reply(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/status":
            return self.reply(404)
        self.reply(200, self.server.pool.status())

    def do_POST(self):
        if not self.server.submit_enabled or self.path != "/check":
            return self.reply(404)
        pool = self.server.pool
        if not pool.admission.acquire(blocking=False):
            return self.reply(429)
        cancel = threading.Event()
        cost = 0
        try:
            length = int(self.headers["Content-Length"])
            if not 4 < length <= 36 * 1024**2:
                return self.reply(413)
            cost = pool.reserve(length)
            if not cost:
                return self.reply(429)
            size = int.from_bytes(self.rfile.read(4), "big")
            if not 0 < size <= min(length - 5, 4 * 1024**2):
                return self.reply(400)
            meta = json.loads(self.rfile.read(size))
            archive = self.rfile.read(length - size - 4)
            if len(archive) != length - size - 4:
                return self.reply(400)
            future = pool.submit(meta, archive, cancel)
            del meta, archive
            while not future.done():
                if select.select([self.connection], [], [], 0.25)[0]:
                    cancel.set()
                    if not future.cancel():
                        future.result()
                    return
            body = json.dumps(future.result()).encode()
        except KeyError:
            return self.reply(422)
        except (ValueError, TypeError, RecursionError):
            return self.reply(400)
        finally:
            cancel.set()
            pool.release(cost)
        self.reply(200, body)


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, pool, submit_enabled):
        self.pool = pool
        self.submit_enabled = submit_enabled
        path.unlink(missing_ok=True)
        super().__init__(str(path), Handler)
        path.chmod(0o660)

    def handle_error(self, request, client_address):
        print("Delivery check connection failed", file=sys.stderr)


if __name__ == "__main__":
    root = Path("/var/lib/taskonaut-checks")
    pool = Pool(json.loads(Path(sys.argv[1]).read_text()))
    with (Server(root / "status/status.sock", pool, False) as status,
          Server(root / "worker/check.sock", pool, True) as worker):
        threading.Thread(target=status.serve_forever, daemon=True).start()
        worker.serve_forever()
