"""Run an untrusted repository in a disposable, resource-limited Docker container.

The operator's image must contain Python 3.11+, support UID/GID 65532, and
provide the configured executables. It must not declare volumes. The host must
provide a local Linux Docker daemon and CLI with the usual security features.
"""

import base64
import json
import queue
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable

# This program is passed as an argument, not read from the repository. PID 1
# observes the attach stream: when the controller disappears it exits, taking
# the command and its descendants with the container.
_GUEST = r'''
import base64, hashlib, io, json, os, pathlib, select, sys, tarfile

def path_parts(value):
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise ValueError("invalid path")
    p = pathlib.PurePosixPath(value)
    if p.is_absolute() or any(x in ("", ".", "..") for x in value.split("/")):
        raise ValueError("invalid path")
    return p.parts

def main():
    payload = json.loads(sys.stdin.buffer.readline())
    raw = base64.b64decode(payload["archive"], validate=True)
    if len(raw) > 32 * 1024 * 1024:
        raise ValueError("archive too large")
    os.mkdir("/work/repo")
    root = pathlib.Path("/work/repo")
    total = 0
    names = set()
    files = {}
    archive_root = None
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        for member in tar:
            parts = path_parts(member.name.rstrip("/"))
            if archive_root is None:
                archive_root = parts[0]
            if parts[0] != archive_root or len(names) >= 10000:
                raise ValueError("invalid archive")
            if len(parts) == 1:
                if not member.isdir():
                    raise ValueError("invalid archive root")
                continue
            relative = parts[1:]
            if relative in names:
                raise ValueError("duplicate path")
            names.add(relative)
            target = root.joinpath(*relative)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                total += member.size
                if total > 128 * 1024 * 1024:
                    raise ValueError("archive too large")
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                oid = hashlib.new("sha1" if payload["oid_length"] == 40 else "sha256")
                oid.update(f"blob {member.size}\0".encode())
                with target.open("xb") as out:
                    while chunk := source.read(65536):
                        out.write(chunk)
                        oid.update(chunk)
                files["/".join(relative)] = ["100755" if member.mode & 0o111 else "100644", oid.hexdigest()]
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
            else:
                raise ValueError("unsupported archive member")
    if not files or hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() != payload["tree_sha256"]:
        raise ValueError("archive does not match the pinned Git tree")
    for action in payload["actions"]:
        if set(action) != {"action", "file_path", "content"} or action["action"] not in ("create", "update"):
            raise ValueError("invalid action")
        target = root.joinpath(*path_parts(action["file_path"]))
        if not isinstance(action["content"], str):
            raise ValueError("invalid content")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x" if action["action"] == "create" else "r+", encoding="utf-8") as out:
            out.write(action["content"])
            out.truncate()
    print("ready", flush=True)
    while True:
        ready, _, _ = select.select([sys.stdin.buffer], [], [], 1)
        if ready and not os.read(0, 1):
            return 0

try:
    sys.exit(main())
except Exception:
    sys.exit(1)
'''


def run_job(
    image: str,
    archive: bytes,
    actions: list[dict],
    checks: list[tuple[str, list[str]]],
    timeout: int,
    cancel: threading.Event,
    progress: Callable[[str, str], None],
    *,
    tree_sha256: str,
    oid_length: int,
) -> str:
    """Return only the outcome; command output never leaves the container."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or timeout <= 0:
        return "failed"
    if cancel.is_set():
        return "canceled"
    if not isinstance(archive, bytes) or len(archive) > 32 * 1024 * 1024:
        return "failed"
    if any(not isinstance(name, str) or not isinstance(argv, list) or not argv
           or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
           for name, argv in checks):
        return "failed"
    deadline = time.monotonic() + timeout
    try:
        # Images with declared volumes would cause Docker to create mounts.
        inspect = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config}}", image],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(timeout, 10), check=True,
        )
        if json.loads(inspect.stdout).get("Volumes"):
            return "failed"
        if cancel.is_set():
            return "canceled"
        if time.monotonic() >= deadline:
            return "timeout"
        payload = json.dumps({"archive": base64.b64encode(archive).decode(), "actions": actions,
                              "tree_sha256": tree_sha256, "oid_length": oid_length},
                             ensure_ascii=True).encode() + b"\n"
        # An empty set still validates the supplied archive and actions.
        for check in checks or [None]:
            result = _run_check(image, payload, check, deadline, cancel, progress)
            if result != "passed":
                return result
        return "passed"
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return "failed"


def _run_check(image, payload, check, deadline, cancel, progress):
    """Run one check against its own freshly materialized container."""
    if cancel.is_set():
        return "canceled"
    if time.monotonic() >= deadline:
        return "timeout"
    name = "delivery-check-" + uuid.uuid4().hex
    proc = None
    command = None
    try:
        proc = subprocess.Popen(
            ["docker", "run", "--rm", "-i", "--name", name, "--pull=never",
             "--network=none", "--read-only", "--user=65532:65532", "--log-driver=none",
             "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--pids-limit=128", "--memory=512m", "--cpus=1",
             "--tmpfs=/work:rw,nosuid,nodev,size=256m,mode=1777",
             "--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777",
             "--workdir=/work", "--no-healthcheck", "--entrypoint=python3",
             image, "-I", "-u", "-c", _GUEST],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        events: queue.Queue = queue.Queue()

        def send():
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass

        def receive():
            events.put(proc.stdout.read(6))

        threading.Thread(target=send, daemon=True).start()
        threading.Thread(target=receive, daemon=True).start()
        while True:
            if cancel.is_set():
                return "canceled"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            try:
                line = events.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if line != b"ready\n":
                return "failed"
            break
        if check is not None:
            check_name, argv = check
            if cancel.is_set():
                return "canceled"
            if time.monotonic() >= deadline:
                return "timeout"
            progress(check_name, "running")
            try:
                command = subprocess.Popen(
                    ["docker", "exec", "--workdir", "/work/repo", name, *argv],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                while command.poll() is None:
                    if cancel.wait(0.1):
                        progress(check_name, "failed")
                        return "canceled"
                    if time.monotonic() >= deadline:
                        progress(check_name, "failed")
                        return "timeout"
                passed = command.returncode == 0 and proc.poll() is None
            except OSError:
                passed = False
            progress(check_name, "passed" if passed else "failed")
            if not passed:
                return "failed"
        return "passed"
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return "failed"
    finally:
        if proc is not None:
            if command is not None and command.poll() is None:
                command.kill()
            # Keep stdin attached until Docker finishes removal. Disconnecting
            # first races the daemon's --rm cleanup against the explicit rm.
            try:
                subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.SubprocessError:
                pass
            if command is not None:
                command.wait()
            proc.stdin.close()
            proc.stdout.close()
