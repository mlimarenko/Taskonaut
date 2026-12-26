"""Prepared runner command protocol. Ingress must be private and authenticated."""
import argparse
import base64
import codecs
import fcntl
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO

from .runner_auth import RunnerAuthority
from .runner_contracts import (
    PreparedRunnerSlot,
    RunnerDesktopObservation,
    RunnerDesktopStartRequest,
    RunnerIdentity,
    identity_digest,
    slot_digest,
)
from .runner_preparation import (
    MARKER,
    Assignment,
    _create,
    _encoded,
    _private,
    _sync,
    require_slot_capability,
)

MAX_OUTPUT = 32 * 1024 * 1024
MAX_REQUEST = 1024 * 1024
CACHE_ROOT = Path("/var/cache/taskonaut")
CACHE_SUBDIRS = (
    ("uv", "UV_CACHE_DIR"),
    ("pip", "PIP_CACHE_DIR"),
    ("npm", "npm_config_cache"),
    ("pnpm", "PNPM_STORE_DIR"),
    ("cargo", "CARGO_HOME"),
)
PREVIEW_MIN_PORT = 10000
PREVIEW_MAX_PORT = 19999
PREVIEW_DEFAULT_TTL = 600
PREVIEW_MAX_TTL = 1800
_FORBIDDEN_BIND_HOSTS = frozenset({"0.0.0.0", "::", "::0", "[::]", "*"})


def _prepare_cache_env(cache_root: Path = CACHE_ROOT) -> dict[str, str]:
    """Return warm package-cache env vars when cache_root is a safe writable dir."""
    try:
        info = os.lstat(cache_root)
    except OSError:
        return {}
    if not stat.S_ISDIR(info.st_mode):
        return {}
    running_as_root = os.geteuid() == 0
    writable_by_guest = (
        (info.st_uid == 10000 and bool(info.st_mode & 0o200))
        or (info.st_gid == 10000 and bool(info.st_mode & 0o020))
        or bool(info.st_mode & 0o002)
    )
    if not writable_by_guest:
        return {}
    try:
        root_fd = os.open(cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return {}
    env: dict[str, str] = {}
    try:
        root_stat = os.fstat(root_fd)
        if not stat.S_ISDIR(root_stat.st_mode):
            return {}
        for subdir, key in CACHE_SUBDIRS:
            sub_fd: int | None = None
            try:
                try:
                    sub_info = os.stat(subdir, dir_fd=root_fd, follow_symlinks=False)
                except FileNotFoundError:
                    os.mkdir(subdir, 0o755, dir_fd=root_fd)
                    sub_fd = os.open(subdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
                    if running_as_root:
                        os.fchown(sub_fd, 10000, 10000)
                    os.fchmod(sub_fd, 0o755)
                    sub_info = os.fstat(sub_fd)
                if not stat.S_ISDIR(sub_info.st_mode):
                    continue
                if running_as_root and not (
                    (sub_info.st_uid == 10000 and bool(sub_info.st_mode & 0o200))
                    or (sub_info.st_gid == 10000 and bool(sub_info.st_mode & 0o020))
                ):
                    continue
                env[key] = str(cache_root / subdir)
            except OSError:
                continue
            finally:
                if sub_fd is not None:
                    os.close(sub_fd)
    finally:
        os.close(root_fd)
    if env:
        env["UV_LINK_MODE"] = "copy"
    return env


def _validate_preview_argv(argv: Any) -> list[str]:
    if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or "\0" in x or not x for x in argv):
        raise ValueError("Invalid preview command")
    for idx, arg in enumerate(argv):
        if arg in _FORBIDDEN_BIND_HOSTS:
            raise ValueError("Preview must bind only to 127.0.0.1")
        if "=" in arg:
            flag, value = arg.split("=", 1)
            if flag.lower() in {"--host", "-h", "--bind", "--hostname"} and value != "127.0.0.1":
                raise ValueError("Preview must bind only to 127.0.0.1")
        if arg.lower() in {"--host", "--bind", "--hostname"} and idx + 1 < len(argv) and argv[idx + 1] != "127.0.0.1":
            raise ValueError("Preview must bind only to 127.0.0.1")
    return list(argv)


class PreviewManager:
    """Single bounded localhost preview process for desktop runners."""

    def __init__(self, workspace: Path, *, cache_root: Path = CACHE_ROOT, drop_privileges: bool | None = None):
        self.workspace = workspace
        self.cache_root = cache_root
        self.drop_privileges = (os.geteuid() == 0) if drop_privileges is None else drop_privileges
        self.lock = threading.RLock()
        self.process: subprocess.Popen | None = None
        self.preview_id: str | None = None
        self.port: int | None = None
        self.expires_at: float | None = None
        self.timer: threading.Timer | None = None

    def _clear_locked(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.process = None
        self.preview_id = None
        self.port = None
        self.expires_at = None

    def _terminate(self, process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    def _reap_if_match(self, preview_id: str) -> None:
        with self.lock:
            if self.preview_id != preview_id or self.process is None:
                return
            process = self.process
            self._clear_locked()
        self._terminate(process)

    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        argv = _validate_preview_argv(body.get("command"))
        port = body.get("port")
        ttl_seconds = body.get("ttl_seconds", PREVIEW_DEFAULT_TTL)
        if type(port) is not int or not PREVIEW_MIN_PORT <= port <= PREVIEW_MAX_PORT:
            raise ValueError("Invalid preview port")
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= PREVIEW_MAX_TTL:
            raise ValueError("Invalid preview TTL")
        with self.lock:
            if self.process is not None:
                if self.process.poll() is None:
                    raise RuntimeError("Preview is already running")
                self._clear_locked()
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError as exc:
                    raise RuntimeError(f"Preview port {port} is unavailable") from exc
            preview_id = hashlib.sha256(os.urandom(16)).hexdigest()[:32]
            expires_at = time.time() + ttl_seconds
            prepared_env = {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": "/home/taskonaut",
                "LANG": "C.UTF-8",
                "DISPLAY": ":99",
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/taskonaut-dbus",
                "XDG_RUNTIME_DIR": "/tmp/taskonaut-xdg",
                "NO_AT_BRIDGE": "0",
                "GTK_A11Y": "always",
                **_prepare_cache_env(self.cache_root),
                "HOST": "127.0.0.1",
                "HOSTNAME": "127.0.0.1",
                "BIND_HOST": "127.0.0.1",
                "PREVIEW_HOST": "127.0.0.1",
                "PREVIEW_PORT": str(port),
                "PORT": str(port),
            }
            command = [
                "/bin/bash", "--noprofile", "--norc", "-p", "-c",
                'cd -- "$1" || exit; shift; exec -- "$@"',
                "taskonaut-preview", str(self.workspace), *argv,
            ]
            popen_kwargs: dict[str, Any] = {
                "cwd": "/",
                "env": prepared_env,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "start_new_session": True,
            }
            if self.drop_privileges:
                popen_kwargs.update({"user": 10000, "group": 10000, "extra_groups": ()})
            process = subprocess.Popen(command, **popen_kwargs)
            timer = threading.Timer(ttl_seconds, self._reap_if_match, args=(preview_id,))
            timer.daemon = True
            self.process = process
            self.preview_id = preview_id
            self.port = port
            self.expires_at = expires_at
            self.timer = timer
            timer.start()
            return {
                "state": "running",
                "preview_id": preview_id,
                "host": "127.0.0.1",
                "port": port,
                "url": f"http://127.0.0.1:{port}",
                "ttl_seconds": ttl_seconds,
                "expires_at": expires_at,
            }

    def stop(self, preview_id: str | None = None) -> dict[str, Any]:
        with self.lock:
            if self.process is None:
                self._clear_locked()
                return {"state": "stopped", "stopped": False}
            if preview_id is not None and preview_id != self.preview_id:
                return {"state": "running", "stopped": False, "preview_id": self.preview_id}
            process = self.process
            stopped_id = self.preview_id
            self._clear_locked()
        self._terminate(process)
        return {"state": "stopped", "stopped": True, "preview_id": stopped_id}


class UnknownCommand(LookupError):
    """The journal holds no receipt for this command identity."""


class Runtime:
    def __init__(
        self,
        identity: RunnerIdentity,
        mode: str,
        root: Path,
        workspace: Path,
        *,
        cache_root: Path = CACHE_ROOT,
        commands_dir: str = "commands",
    ):
        if mode not in {"shell", "desktop"}:
            raise ValueError("Invalid mode")
        self.identity, self.mode, self.root, self.workspace = identity, mode, root, workspace
        self.cache_root = cache_root
        self.commands_dir = commands_dir
        self.lock = threading.RLock()
        self.processes: dict[str, subprocess.Popen] = {}
        self.monitoring: set[str] = set()

    def _id(self, body: dict) -> str:
        value = body.get("id")
        if not isinstance(value, str) or len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError("Invalid command ID")
        return value

    @staticmethod
    def _save(path: Path, value: dict) -> None:
        temporary = path.with_suffix(".tmp")
        with temporary.open("w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def dispatch(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "/health":
            return {**self.identity.model_dump(), "mode": self.mode, "status": "ready", "protocol": 2}
        if body.get("identity") != self.identity.model_dump() or body.get("mode") != self.mode:
            raise PermissionError("Runner identity mismatch")
        with self.lock:
            job = self._id(body)
            directory = self.root / self.commands_dir / job
            receipt = directory / "receipt.json"
            if path == "/command":
                argv, env, timeout = body.get("command"), body.get("env", {}), body.get("timeout")
                pinned = any(key in body for key in ("cwd", "stdin", "max_output_bytes"))
                cwd = body.get("cwd", ".")
                stdin = body.get("stdin", "")
                output_limit = body.get("max_output_bytes", MAX_OUTPUT)
                if (not isinstance(argv, list) or not argv or any(not isinstance(x, str) or "\0" in x for x in argv)
                    or not isinstance(env, dict) or any(not isinstance(k, str) or not k or "=" in k or "\0" in k
                    or not isinstance(v, str) or "\0" in v for k, v in env.items())
                    or (timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 900))):
                    raise ValueError("Invalid command")
                if pinned and (env or not isinstance(cwd, str) or not cwd or "\0" in cwd
                    or cwd.startswith("/") or "\\" in cwd or any(part in {"", ".", ".."} for part in cwd.split("/") if cwd != ".")
                    or not isinstance(stdin, str) or len(stdin.encode()) > 65536
                    or type(output_limit) is not int or not 1 <= output_limit <= 65536
                    or type(timeout) is not int or not 1 <= timeout <= 900):
                    raise ValueError("Invalid pinned command")
                fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if receipt.exists():
                    saved = json.loads(receipt.read_text())
                    if saved["fingerprint"] != fingerprint:
                        raise ValueError("Command identity collision")
                    return saved
                if self.processes:
                    raise RuntimeError("Runner is busy")
                cwd_fd = None
                if pinned:
                    cwd_fd = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        for component in (() if cwd == "." else cwd.split("/")):
                            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cwd_fd)
                            os.close(cwd_fd)
                            cwd_fd = next_fd
                    except BaseException:
                        os.close(cwd_fd)
                        raise
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._save(receipt, {"fingerprint": fingerprint, "state": "uncertain"})
                for name in ("stdout", "stderr"):
                    (directory / name).touch()
                prepared_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/taskonaut", "LANG": "C.UTF-8"}
                prepared_env.update(_prepare_cache_env(self.cache_root))
                if self.mode == "desktop":
                    prepared_env.update({"DISPLAY": ":99", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/taskonaut-dbus",
                                         "XDG_RUNTIME_DIR": "/tmp/taskonaut-xdg", "NO_AT_BRIDGE": "0", "GTK_A11Y": "always"})
                try:
                    # Popen changes cwd before dropping UID; enter the private project
                    # only after the child has acquired its workspace identity.
                    command = ["/bin/bash", "--noprofile", "--norc", "-p", "-c",
                               'cd -- "$1" || exit; shift; exec -- "$@"',
                               "taskonaut-workspace", f"/proc/self/fd/{cwd_fd}" if pinned else str(self.workspace), *argv]
                    process = subprocess.Popen(command, cwd="/", env={**prepared_env, **env}, stdin=subprocess.PIPE if pinned else subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                               user=10000, group=10000, extra_groups=(), pass_fds=(cwd_fd,) if cwd_fd is not None else ())
                except OSError:
                    self._save(receipt, {"fingerprint": fingerprint, "state": "done", "exit_code": 127,
                                         "timed_out": False, "output_limited": False})
                    return {"state": "done"}
                finally:
                    if cwd_fd is not None:
                        os.close(cwd_fd)
                self.processes[job] = process
                self.monitoring.add(job)
                try:
                    input_stream = process.stdin
                    if pinned and input_stream is None:
                        raise RuntimeError("Pinned command input pipe is unavailable")
                    thread_args = (job, process, directory, fingerprint, timeout or 900)
                    if pinned:
                        thread_args += (output_limit, True)
                    threading.Thread(target=self._wait, args=thread_args, daemon=True).start()
                    if pinned:
                        def feed(stream: BinaryIO) -> None:
                            try:
                                stream.write(stdin.encode())
                                stream.close()
                            except (BrokenPipeError, OSError):
                                pass  # The child closed input before consuming it.
                        threading.Thread(target=feed, args=(input_stream,), daemon=True).start()
                except BaseException:
                    try:
                        self._abort_unmonitored(job, process)
                    finally:
                        if process.stdout is not None:
                            process.stdout.close()
                        if process.stderr is not None:
                            process.stderr.close()
                        self.monitoring.discard(job)
                    raise  # Keep the busy fence and durable uncertain receipt.
                return {"state": "running"}
            if path == "/command/stop":
                self._stop(job)
                return {"ok": True}
            if path != "/command/read":
                raise ValueError("Unknown operation")
            if not receipt.exists():
                raise UnknownCommand("No such command")
            saved = json.loads(receipt.read_text())
            if saved["state"] == "uncertain" and job in self.monitoring:
                saved["state"] = "running"
            result = {k: saved[k] for k in ("state", "exit_code", "timed_out", "output_limited", "fingerprint") if k in saved}
            for name in ("stdout", "stderr"):
                offset = body.get(name, 0)
                if type(offset) is not int or offset < 0:
                    raise ValueError("Invalid output offset")
                with (directory / name).open("rb") as stream:
                    stream.seek(offset)
                    result[name] = base64.b64encode(stream.read(128 * 1024)).decode()
            return result

    def stop_all(self, timeout: float = 5.0) -> None:
        with self.lock:
            processes = list(self.processes.items())
        for job, process in processes:
            if process.poll() is not None:
                continue
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.wait(timeout=min(2.0, timeout))
            except subprocess.TimeoutExpired:
                pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if not self.monitoring:
                    break
            threading.Event().wait(0.01)
        with self.lock:
            self.processes.clear()
            self.monitoring.clear()

    def _stop(self, job: str) -> None:
        with self.lock:
            process = self.processes.get(job) if job in self.monitoring else None
            if process:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # Process already exited.

    @staticmethod
    def _group_running(pgid: int) -> bool:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            except FileNotFoundError:
                continue  # A process exited while enumerating /proc.
            if int(fields[2]) == pgid and fields[0] != "Z":
                return True
        return False

    def _wait(self, job: str, process: subprocess.Popen, directory: Path, fingerprint: str, timeout: float | None, output_limit: int = MAX_OUTPUT + 1, pinned: bool = False) -> None:
        try:
            self._monitor_command(job, process, directory, fingerprint, timeout, output_limit, pinned)
        except BaseException:
            self._abort_unmonitored(job, process)
            raise
        finally:
            with self.lock:
                self.monitoring.discard(job)

    def _abort_unmonitored(self, job: str, process: subprocess.Popen) -> None:
        # An unreaped leader reserves the PGID, so it is safe to signal its group.
        # Once reaped, never signal that numeric ID: it could have been reused.
        if process.returncode is not None:
            return
        try:
            try:
                self._stop(job)
            except OSError:
                process.kill()  # Still terminate the owned leader if group signaling failed.
        finally:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                # Retain the busy fence and uncertain receipt if termination is not observed.
                pass

    def _monitor_command(self, job: str, process: subprocess.Popen, directory: Path, fingerprint: str, timeout: float | None, output_limit: int = MAX_OUTPUT + 1, pinned: bool = False) -> None:
        total = 0
        limit_cause = None
        output_lock = threading.Lock()
        def collect(name: str, source: Any) -> None:
            nonlocal total, limit_cause
            decoder = codecs.getincrementaldecoder("utf-8")("replace") if pinned else None
            with (directory / name).open("ab") as target:
                def retain(chunk: bytes) -> None:
                    nonlocal total, limit_cause
                    with output_lock:
                        remaining = max(0, output_limit - total)
                        piece = chunk[:remaining]
                        if pinned:
                            piece = piece.decode("utf-8", "ignore").encode()
                        target.write(piece)
                        target.flush()
                        total += len(piece)
                        if len(piece) < len(chunk) and limit_cause is None:
                            limit_cause = "output"
                            self._stop(job)
                while chunk := source.read1(65536):
                    retain(decoder.decode(chunk).encode() if decoder else chunk)
                if decoder:
                    retain(decoder.decode(b"", final=True).encode())
            source.close()
        threads = [threading.Thread(target=collect, args=(name, stream), daemon=True)
                   for name, stream in (("stdout", process.stdout), ("stderr", process.stderr))]
        for index, thread in enumerate(threads):
            try:
                thread.start()
            except BaseException:
                try:
                    self._abort_unmonitored(job, process)
                finally:
                    for stream in (process.stdout, process.stderr)[index:]:
                        if stream is not None:
                            stream.close()
                raise
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with output_lock:
                if limit_cause is None:
                    limit_cause = "timeout"
            self._stop(job)
            code = process.wait()
        # The foreground leader may have left ordinary children behind even on success.
        self._stop(job)
        deadline = time.monotonic() + 2
        while self._group_running(process.pid):
            if time.monotonic() >= deadline:
                return  # A surviving group makes the durable outcome uncertain.
            threading.Event().wait(.01)
        for thread in threads:
            thread.join(timeout=2)
        if any(thread.is_alive() for thread in threads):
            # A surviving pipe writer makes completion unobservable. Keep the durable
            # receipt uncertain and the workspace busy rather than report success.
            return
        with self.lock:
            self._save(directory / "receipt.json", {"fingerprint": fingerprint, "state": "done", "exit_code": code,
                "timed_out": limit_cause == "timeout", "output_limited": limit_cause == "output"})
            self.processes.pop(job, None)


def load_identity(path: Path) -> RunnerIdentity:
    # Identity is supplied by a root-owned immutable image/config mount, not the workspace.
    for item in (path, *path.parents):
        info = item.stat()
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise PermissionError("Runner identity path must be root-owned and immutable")
    return RunnerIdentity.model_validate_json(path.read_bytes())


def load_slot(path: Path) -> PreparedRunnerSlot:
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise PermissionError("Runner slot path must be root-owned and immutable")
    return PreparedRunnerSlot.model_validate_json(path.read_bytes())


def configured_input() -> tuple[RunnerIdentity | None, PreparedRunnerSlot | None]:
    identity = Path("/etc/taskonaut/runner-identity.json")
    slot = Path("/etc/taskonaut/runner-slot.json")
    has_identity, has_slot = os.path.lexists(identity), os.path.lexists(slot)
    if has_identity == has_slot:
        raise ValueError("Exactly one runner identity or slot is required")
    return (load_identity(identity), None) if has_identity else (None, load_slot(slot))


def prepare_desktop_runtime(root: Path, *, resume: bool) -> None:
    """Reuse private XDG storage and remove only validated stale service endpoints."""
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    x11_fd = None
    try:
        info = os.fstat(root_fd)
        if info.st_uid != 0 or info.st_gid != 0:
            raise PermissionError("Invalid desktop temporary root")
        try:
            os.mkdir("taskonaut-xdg", 0o700, dir_fd=root_fd)
        except FileExistsError:
            pass  # The same private directory can survive a clean container restart.
        xdg = os.stat("taskonaut-xdg", dir_fd=root_fd, follow_symlinks=False)
        if (not stat.S_ISDIR(xdg.st_mode) or xdg.st_uid != 10000 or xdg.st_gid != 10000
                or stat.S_IMODE(xdg.st_mode) != 0o700):
            raise PermissionError("Invalid desktop runtime directory")

        endpoints = []
        try:
            x11 = os.stat(".X11-unix", dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass  # Xvfb creates the directory on its first start.
        else:
            if (not stat.S_ISDIR(x11.st_mode) or (x11.st_uid, x11.st_gid) not in {(0, 0), (10000, 10000)}
                    or stat.S_IMODE(x11.st_mode) != 0o1777):
                raise PermissionError("Invalid X11 socket directory")
            x11_fd = os.open(".X11-unix", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
            if os.fstat(x11_fd).st_ino != x11.st_ino or os.fstat(x11_fd).st_dev != x11.st_dev:
                raise PermissionError("X11 socket directory changed")
            endpoints.append((x11_fd, "X99", "socket"))
        endpoints.extend(((root_fd, "taskonaut-dbus", "socket"), (root_fd, ".X99-lock", "lock")))
        stale = []
        for directory, name, kind in endpoints:
            try:
                item = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not resume or (item.st_uid, item.st_gid) != (10000, 10000):
                raise PermissionError("Unexpected desktop runtime endpoint")
            mode = stat.S_IMODE(item.st_mode)
            if kind == "socket":
                if not stat.S_ISSOCK(item.st_mode) or mode not in {0o700, 0o755, 0o777}:
                    raise PermissionError("Invalid desktop service socket")
            else:
                if not stat.S_ISREG(item.st_mode) or mode != 0o444:
                    raise PermissionError("Invalid X11 lock")
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    opened = os.fstat(fd)
                    value = os.read(fd, 32)
                    if ((opened.st_dev, opened.st_ino) != (item.st_dev, item.st_ino)
                            or not value.strip().isdigit() or len(value) >= 32):
                        raise PermissionError("Invalid X11 lock contents")
                finally:
                    os.close(fd)
            stale.append((directory, name, item.st_dev, item.st_ino))
        for directory, name, dev, ino in stale:
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (dev, ino):
                raise PermissionError("Desktop runtime endpoint changed")
            os.unlink(name, dir_fd=directory)
    finally:
        if x11_fd is not None:
            os.close(x11_fd)
        os.close(root_fd)


def desktop_guest() -> None:
    """Hold the profile lock and own only capability-free desktop children."""
    import ctypes

    if os.getuid() != 10000 or os.getgid() != 10000 or os.getgroups():
        raise PermissionError("Desktop guest identity is invalid")
    caps = {parts[0]: parts[1] for line in Path("/proc/self/status").read_text().splitlines()
            if (parts := line.split()) and parts[0] in {"CapEff:", "CapPrm:", "CapInh:", "CapAmb:"}}
    if len(caps) != 4 or any(int(value, 16) for value in caps.values()):
        raise PermissionError("Desktop guest has capabilities")
    if os.getpgrp() != os.getpid():
        raise PermissionError("Desktop guest requires an isolated process group")
    parent = os.getppid()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
        raise RuntimeError("Cannot fence desktop guest to supervisor")
    signal.signal(signal.SIGTERM, lambda *_: os.killpg(os.getpgrp(), signal.SIGKILL))
    home = Path(os.environ["HOME"])
    profile = home / ".taskonaut-browser"
    if sys.argv[1:] == ["create"]:
        profile.mkdir(mode=0o700)
    elif sys.argv[1:] != ["resume"]:
        raise ValueError("Invalid desktop profile operation")
    fd = os.open(profile, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    children: list[subprocess.Popen] = []
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        names = ("SingletonLock", "SingletonSocket", "SingletonCookie")
        for name in names:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISLNK(info.st_mode):
                raise RuntimeError("Unexpected Chromium singleton file type")
        info = os.fstat(fd)
        print(f"PROFILE {info.st_dev} {info.st_ino}", flush=True)
        if sys.stdin.buffer.readline(16) != b"START\n":
            raise RuntimeError("Profile receipt was not committed")
        for name in names:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass  # Chromium does not require every singleton link.

        def launch(*args: str) -> subprocess.Popen:
            child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=os.environ)
            children.append(child)
            return child

        prepare_desktop_runtime(Path("/tmp"), resume=sys.argv[1] == "resume")
        bus = launch("dbus-daemon", "--session", "--nofork", "--address=unix:path=/tmp/taskonaut-dbus")
        display = launch("Xvfb", ":99", "-screen", "0", "1280x800x24", "-nolisten", "tcp")
        deadline = time.monotonic() + 15
        for path, child in (("/tmp/taskonaut-dbus", bus), ("/tmp/.X11-unix/X99", display)):
            while True:
                try:
                    with socket.socket(socket.AF_UNIX) as probe:
                        probe.settimeout(.2)
                        probe.connect(path)
                    break
                except OSError:
                    if child.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("Desktop bus or display did not start") from None
                    threading.Event().wait(.1)
        launch("openbox", "--sm-disable")
        subprocess.run(["dbus-send", "--session", "--print-reply", "--dest=org.a11y.Bus", "/org/a11y/bus",
                        "org.freedesktop.DBus.Properties.Set", "string:org.a11y.Status",
                        "string:ScreenReaderEnabled", "variant:boolean:true"], env=os.environ,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=15)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 9222))
        browser = launch("chromium", "--no-sandbox", "--disable-dev-shm-usage", "--no-first-run",
                         "--force-renderer-accessibility", f"--user-data-dir={profile}",
                         "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9222", "about:blank")
        deadline = time.monotonic() + 30
        while True:
            if browser.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Chromium CDP did not become ready")
            connection = http.client.HTTPConnection("127.0.0.1", 9222, timeout=1)
            try:
                connection.request("GET", "/json/version")
                response = connection.getresponse()
                data = json.loads(response.read(65537))
                if (response.status == 200 and isinstance(data, dict) and isinstance(data.get("Browser"), str)
                        and data.get("webSocketDebuggerUrl", "").startswith("ws://127.0.0.1:9222/devtools/browser/")):
                    break
            except (OSError, ValueError, http.client.HTTPException):
                pass  # CDP may not have bound its loopback port yet.
            finally:
                connection.close()
            threading.Event().wait(.1)
        common = ("x11vnc", "-display", ":99", "-localhost", "-forever", "-nopw", "-safer", "-quiet")
        control = launch(*common, "-rfbport", "5900", "-nevershared", "-dontdisconnect", "-norc", "-nothreads",
                         "-accept", 'test "$RFB_CLIENT_COUNT" = 0', "-gone",
                         shlex.join([sys.executable, "/opt/taskonaut/helpers/desktop.py", "--vnc-disconnect"]))
        view = launch(*common, "-rfbport", "5901", "-shared", "-viewonly", "-nosetclipboard", "-nosetprimary")
        deadline = time.monotonic() + 15
        for port, child in ((5900, control), (5901, view)):
            while True:
                if child.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Desktop VNC did not become ready")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=.2):
                        break
                except OSError:
                    threading.Event().wait(.1)
        print("READY", flush=True)
        while all(child.poll() is None for child in children):
            threading.Event().wait(.2)
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in reversed(children):
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        os.close(fd)
        os.killpg(os.getpgrp(), signal.SIGKILL)


class DesktopLifecycle:
    """Explicit, journal-fenced desktop startup for one prepared assignment."""

    def __init__(self, slot: PreparedRunnerSlot, root: Path, home: Path, *, launcher=None, mode: str = "desktop"):
        self.slot, self.root, self.home = slot, root, home
        self.mode = mode
        self.launcher = launcher or self._launch
        self.process = None
        self.lock = threading.RLock()
        self.launch_gate = threading.Lock()
        self.cancel_start = threading.Event()
        self.lease = os.open(root / "desktop-supervisor.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(self.lease)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                raise PermissionError("Invalid supervisor lock")
            fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(self.lease)
            raise

    def _launch(self, create: bool):
        from concurrent.futures import Future

        code = ('import sys; sys.path.insert(0,"/opt/taskonaut/python"); '
                'from taskonaut.runner_service import desktop_guest; desktop_guest()')
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.home), "LANG": "C.UTF-8",
               "DISPLAY": ":99", "XDG_RUNTIME_DIR": "/tmp/taskonaut-xdg",
               "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/taskonaut-dbus",
               "NO_AT_BRIDGE": "0", "GTK_A11Y": "always", "TMPDIR": "/tmp",
               "PYTHONPATH": "/opt/taskonaut/python:/opt/taskonaut/helpers"}
        launched = Future()

        def own_guest() -> None:
            try:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-c", code, "create" if create else "resume"],
                    env=env, user=10000, group=10000, extra_groups=(), start_new_session=True,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except BaseException as exc:  # noqa: BLE001 - propagate every launch failure to the waiting thread
                launched.set_exception(exc)
                return
            launched.set_result(process)
            # Linux PDEATHSIG follows the creating thread, not just its process.
            # Keep that thread alive until the guest exits, including after HTTP reply.
            process.wait()

        threading.Thread(target=own_guest, name="desktop-guest-owner", daemon=True).start()
        return launched.result()

    def _record(self) -> dict | None:
        try:
            value = json.loads(_private(self.root / "desktop-start.json"))
        except FileNotFoundError:
            return None
        if (not isinstance(value, dict) or set(value) != {"start_id", "identity", "state", "generation"}
                or not isinstance(value["start_id"], str) or not value["start_id"]
                or not isinstance(value["generation"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["generation"])
                or value["state"] not in {"starting", "ready"}):
            raise PermissionError("Invalid desktop start receipt")
        return value

    def _history(self, start_id: str) -> dict | None:
        name = hashlib.sha256(start_id.encode()).hexdigest()
        try:
            value = json.loads(_private(self.root / f"desktop-history-{name}.json"))
        except FileNotFoundError:
            return None
        if not isinstance(value, dict) or value.get("start_id") != start_id or value.get("state") != "ready":
            raise PermissionError("Invalid desktop start history")
        return value

    def _clean_matches(self, record: dict) -> bool:
        try:
            raw = _private(self.root / "desktop-start.json")
            generation = _private(self.root / "desktop-generation.json")
            clean = _private(self.root / "desktop-clean-stop.json")
        except FileNotFoundError:
            return False
        expected = {"version": 1, "slot_digest": slot_digest(self.slot),
                    "identity_digest": identity_digest(RunnerIdentity.model_validate(record["identity"])),
                    "generation": record["generation"], "start_sha256": hashlib.sha256(raw).hexdigest()}
        return (record["state"] == "ready" and generation == _encoded({"generation": record["generation"]})
                and clean == _encoded(expected) and not os.path.lexists(self.root / "desktop-launch.pending"))

    def observe(self, start_id: str | None = None) -> RunnerDesktopObservation:
        with self.lock:
            record = self._record()
            if start_id is not None and (record is None or record["start_id"] != start_id):
                history = self._history(start_id)
                if history is not None:
                    return RunnerDesktopObservation(status="stopped", start_id=start_id)
                return RunnerDesktopObservation(status="stopped", start_id=None)
            if record is None:
                return RunnerDesktopObservation(status="stopped", start_id=None)
            status = "uncertain"
            if self.process is not None and self.process.poll() is None:
                status = "ready" if record["state"] == "ready" else "starting"
            elif self._clean_matches(record):
                status = "stopped"
            return RunnerDesktopObservation(status=status, start_id=record["start_id"])

    def _profile_receipt(self, identity: RunnerIdentity) -> dict:
        home = self.home.stat(follow_symlinks=False)
        profile = (self.home / ".taskonaut-browser").stat(follow_symlinks=False)
        if (not stat.S_ISDIR(home.st_mode) or home.st_uid != 10000 or home.st_gid != 10000
                or not stat.S_ISDIR(profile.st_mode) or profile.st_uid != 10000 or profile.st_gid != 10000
                or profile.st_mode & 0o077):
            raise PermissionError("Invalid desktop profile ownership")
        return {"version": 1, "slot_digest": slot_digest(self.slot), "identity_digest": identity_digest(identity),
                "preparation_sha256": hashlib.sha256(_private(self.root / "preparation.json")).hexdigest(),
                "home": [home.st_dev, home.st_ino], "profile": [profile.st_dev, profile.st_ino]}

    def _line(self, process, timeout: int = 30) -> bytes:
        if process.stdout is None:
            raise RuntimeError("Desktop startup channel unavailable")
        deadline = time.monotonic() + timeout
        line = bytearray()
        while len(line) < 128:
            if self.cancel_start.is_set():
                raise RuntimeError("Desktop startup cancelled by drain")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Desktop startup outcome is uncertain")
            if not select.select([process.stdout], [], [], min(remaining, .05))[0]:
                continue
            chunk = os.read(process.stdout.fileno(), 1)
            if not chunk:
                break
            line.extend(chunk)
            if chunk == b"\n":
                break
        if self.cancel_start.is_set():
            raise RuntimeError("Desktop startup cancelled by drain")
        return bytes(line)

    def start(self, request: RunnerDesktopStartRequest) -> RunnerDesktopObservation:
        with self.lock:
            lock = os.open(self.root / "desktop-start.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(lock)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                    raise PermissionError("Invalid desktop start lock")
                fcntl.flock(lock, fcntl.LOCK_EX)
                return self._start_locked(request)
            finally:
                os.close(lock)

    def _start_locked(self, request: RunnerDesktopStartRequest) -> RunnerDesktopObservation:
            if self.lease is None:
                raise PermissionError("Supervisor lock is not held")
            record = self._record()
            identity = request.identity.model_dump()
            if record is not None:
                if record["identity"] != identity:
                    raise PermissionError("Desktop assignment changed")
                if record["start_id"] == request.start_id:
                    return self.observe(request.start_id)
                history = self._history(request.start_id)
                if history is not None:
                    if history["identity"] != identity:
                        raise PermissionError("Desktop start identity changed")
                    return self.observe(request.start_id)
                if (self.process is not None and self.process.poll() is None) or not self._clean_matches(record):
                    raise PermissionError("Desktop start already fenced")
                name = hashlib.sha256(record["start_id"].encode()).hexdigest()
                history_path = self.root / f"desktop-history-{name}.json"
                try:
                    _create(history_path, _encoded(record))
                except FileExistsError:
                    if _private(history_path) != _encoded(record):
                        raise PermissionError("Desktop start history mismatch") from None
            elif any(os.path.lexists(self.root / name) for name in
                     ("desktop-generation.json", "desktop-clean-stop.json", "desktop-launch.pending")):
                raise PermissionError("Incomplete desktop generation")
            profile = self.home / ".taskonaut-browser"
            receipt_path = self.root / "desktop-profile.json"
            has_profile = os.path.lexists(profile)
            has_receipt = os.path.lexists(receipt_path)
            if has_profile != has_receipt:
                raise PermissionError("Desktop profile lacks provenance")
            if has_profile:
                if record is None:
                    raise PermissionError("Desktop profile has no completed start")
                if _private(receipt_path) != _encoded(self._profile_receipt(request.identity)):
                    raise PermissionError("Desktop profile provenance mismatch")
            else:
                if self.mode == "unified":
                    if os.path.lexists(self.root / "desktop-profile-intent.json"):
                        raise PermissionError("Desktop home is not virgin")
                elif set(os.listdir(self.home)) != {MARKER} or os.path.lexists(self.root / "desktop-profile-intent.json"):
                    raise PermissionError("Desktop home is not virgin")
                _create(self.root / "desktop-profile-intent.json", _encoded({
                    "version": 1, "slot_digest": slot_digest(self.slot), "identity_digest": identity_digest(request.identity),
                    "preparation_sha256": hashlib.sha256(_private(self.root / "preparation.json")).hexdigest(),
                }))
            generation = os.urandom(32).hex()
            _create(self.root / "desktop-launch.pending", _encoded({"generation": generation, "start_id": request.start_id}))
            clean = self.root / "desktop-clean-stop.json"
            if os.path.lexists(clean):
                clean.unlink()
                _sync(self.root)
            next_generation = self.root / "desktop-generation.next"
            _create(next_generation, _encoded({"generation": generation}))
            os.replace(next_generation, self.root / "desktop-generation.json")
            _sync(self.root)
            record = {"start_id": request.start_id, "identity": identity, "state": "starting", "generation": generation}
            next_start = self.root / "desktop-start.next"
            _create(next_start, _encoded(record))
            os.replace(next_start, self.root / "desktop-start.json")
            _sync(self.root)
            try:
                with self.launch_gate:
                    if self.cancel_start.is_set():
                        raise RuntimeError("Desktop startup cancelled by drain")
                    self.process = self.launcher(not has_profile)
                line = self._line(self.process)
                current = self._profile_receipt(request.identity)
                if line != f"PROFILE {current['profile'][0]} {current['profile'][1]}\n".encode():
                    raise PermissionError("Locked desktop profile changed")
                with self.launch_gate:
                    if self.cancel_start.is_set():
                        raise RuntimeError("Desktop startup cancelled by drain")
                    if has_profile:
                        if _private(receipt_path) != _encoded(current):
                            raise PermissionError("Desktop profile changed")
                    else:
                        _create(receipt_path, _encoded(current))
                    if self.process.stdin is None:
                        raise RuntimeError("Desktop startup channel unavailable")
                    self.process.stdin.write(b"START\n")
                    self.process.stdin.flush()
                if self._line(self.process, timeout=90) != b"READY\n":
                    raise RuntimeError("Desktop startup outcome is uncertain")
                with self.launch_gate:
                    if self.cancel_start.is_set():
                        raise RuntimeError("Desktop startup cancelled by drain")
                    ready = self.root / "desktop-start.ready"
                    _create(ready, _encoded({**record, "state": "ready"}))
                    os.replace(ready, self.root / "desktop-start.json")
                    _sync(self.root)
                    (self.root / "desktop-launch.pending").unlink()
                    _sync(self.root)
                return self.observe()
            except BaseException:
                with self.launch_gate:
                    if not self.cancel_start.is_set():
                        self.close()
                raise

    def mark_clean(self, identity: RunnerIdentity) -> None:
        """Record a clean stop only after PID 1 has fenced the namespace."""
        with self.lock:
            if self.lease is None:
                raise PermissionError("Supervisor lock is not held")
            record = self._record()
            if record is None or record["state"] != "ready" or os.path.lexists(self.root / "desktop-launch.pending"):
                return
            if record["identity"] != identity.model_dump():
                raise PermissionError("Desktop assignment changed")
            generation = _private(self.root / "desktop-generation.json")
            if generation != _encoded({"generation": record["generation"]}):
                raise PermissionError("Desktop generation mismatch")
            raw = _private(self.root / "desktop-start.json")
            receipt = {"version": 1, "slot_digest": slot_digest(self.slot),
                       "identity_digest": identity_digest(RunnerIdentity.model_validate(record["identity"])),
                       "generation": record["generation"], "start_sha256": hashlib.sha256(raw).hexdigest()}
            path = self.root / "desktop-clean-stop.json"
            try:
                _create(path, _encoded(receipt))
            except FileExistsError:
                if _private(path) != _encoded(receipt):
                    raise PermissionError("Conflicting desktop clean-stop receipt") from None

    def release(self) -> None:
        if self.lease is not None:
            os.close(self.lease)
            self.lease = None

    def close(self) -> None:
        process = self.process
        self.process = None
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


class SlotRuntime:
    def __init__(self, slot: PreparedRunnerSlot, root: Path, workspace: Path, home: Path, downloads: Path,
                 *, mode: str = "shell"):
        self.slot = slot
        self.mode = mode
        self.assignment = Assignment(slot, workspace, home, root, downloads, mode=mode)
        self.root, self.workspace = root, workspace
        self.lock = threading.RLock()
        self.runtime: Runtime | None = None
        self.shell_runtime: Runtime | None = None
        self.desktop_runtime: Runtime | None = None
        self.draining = False
        self.desktop = DesktopLifecycle(slot, root, home, mode=mode) if mode in {"desktop", "unified"} else None
        self.preview = PreviewManager(workspace) if mode in {"desktop", "unified"} else None
        self._refresh()

    def _active_runtimes(self) -> tuple[Runtime, ...]:
        items: list[Runtime] = []
        for candidate in (self.shell_runtime, self.desktop_runtime, self.runtime):
            if candidate is not None and candidate not in items:
                items.append(candidate)
        return tuple(items)

    def _refresh(self) -> Runtime | None:
        identity = self.assignment.load()
        if identity is not None:
            if self.mode == "unified":
                if self.shell_runtime is None or self.desktop_runtime is None:
                    self.shell_runtime = Runtime(
                        identity, "shell", self.root, self.workspace, commands_dir="shell-commands",
                    )
                    self.desktop_runtime = Runtime(
                        identity, "desktop", self.root, self.workspace, commands_dir="desktop-commands",
                    )
                    self.runtime = self.shell_runtime
                elif self.shell_runtime.identity != identity or self.desktop_runtime.identity != identity:
                    raise PermissionError("Retained assignment changed")
            elif self.runtime is None:
                self.runtime = Runtime(identity, self.mode, self.root, self.workspace)
            elif self.runtime.identity != identity:
                raise PermissionError("Retained assignment changed")
        elif self.runtime is not None or self.shell_runtime is not None or self.desktop_runtime is not None:
            raise PermissionError("Retained assignment disappeared")
        return self.runtime

    def expected_digest(self, path: str) -> str:
        if path in {"/assignment", "/assignment/read", "/reset"}:
            return slot_digest(self.slot)
        with self.lock:
            runtime = self._refresh()
            if runtime is None:
                raise ValueError("Slot is unassigned")
            return identity_digest(runtime.identity)

    def reset(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Stop all workload processes, fence UID 10000, wipe slot state, and return unassigned."""
        with self.lock:
            if self.draining:
                raise PermissionError("Runner is draining")
            if body:
                if "slot" in body and PreparedRunnerSlot.model_validate(body["slot"]) != self.slot:
                    raise PermissionError("Reset slot does not match configured slot")
                reservation = body.get("reservation_id")
                if reservation is not None and (
                    not isinstance(reservation, str) or not re.fullmatch(r"[0-9a-f]{64}", reservation)
                ):
                    raise ValueError("Invalid reservation ID")
            if self.preview is not None:
                self.preview.stop()
            for runtime in self._active_runtimes():
                runtime.stop_all()
            if self.desktop is not None:
                self.desktop.close()
            fence_guest_processes(uid=10000)
            result = self.assignment.reset()
            self.runtime = None
            self.shell_runtime = None
            self.desktop_runtime = None
            if self.desktop is not None:
                self.desktop.process = None
            return result

    def dispatch(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if self.draining:
                raise PermissionError("Runner is draining")
            if path == "/reset":
                return self.reset(body)
            if path in {"/assignment", "/assignment/read"}:
                result = self.assignment.access(body, create=path == "/assignment")
                self._refresh()
                return result
            runtime = self._refresh()
            if runtime is None:
                raise PermissionError("Slot is unassigned")
            if path == "/health" and self.mode == "unified":
                return {**runtime.identity.model_dump(), "mode": "unified", "status": "ready", "protocol": 2}
            if path in {"/desktop/start", "/desktop/read"}:
                if self.desktop is None:
                    raise ValueError("Desktop is unavailable")
                request = RunnerDesktopStartRequest.model_validate(body)
                if request.identity != runtime.identity:
                    raise PermissionError("Runner identity mismatch")
                observation = (self.desktop.start(request) if path == "/desktop/start"
                               else self.desktop.observe(request.start_id))
                if observation.start_id not in (None, request.start_id):
                    raise PermissionError("Desktop start identity mismatch")
                return observation.model_dump()
            if path in {"/preview/start", "/preview/stop"}:
                if self.preview is None:
                    raise ValueError("Preview is unavailable")
                if self.mode != "unified" and self.desktop is not None and self.desktop.observe().status != "ready":
                    raise PermissionError("Desktop is not ready")
                allowed_modes = {"shell", "desktop", "unified"} if self.mode == "unified" else {self.mode}
                if body.get("identity") != runtime.identity.model_dump() or body.get("mode") not in allowed_modes:
                    raise PermissionError("Runner identity mismatch")
                if path == "/preview/start":
                    return self.preview.start(body)
                preview_id = body.get("preview_id")
                if preview_id is not None and (not isinstance(preview_id, str) or not preview_id):
                    raise ValueError("Invalid preview identity")
                return self.preview.stop(preview_id)
            if self.mode == "unified":
                req_mode = body.get("mode")
                if req_mode == "shell":
                    assert self.shell_runtime is not None
                    return self.shell_runtime.dispatch(path, body)
                if req_mode == "desktop":
                    if self.desktop is not None and self.desktop.observe().status != "ready":
                        raise PermissionError("Desktop is not ready")
                    assert self.desktop_runtime is not None
                    return self.desktop_runtime.dispatch(path, body)
                raise PermissionError("Runner mode mismatch")
            if self.desktop is not None and path != "/health" and self.desktop.observe().status != "ready":
                raise PermissionError("Desktop is not ready")
            return runtime.dispatch(path, body)

    def begin_draining(self) -> None:
        if self.desktop is None:
            self.draining = True
        else:
            with self.desktop.launch_gate:
                self.draining = True
                self.desktop.cancel_start.set()

    def drain(self) -> RunnerIdentity | None:
        self.begin_draining()
        with self.lock:
            current = self._refresh()
            return current.identity if current is not None else None


def require_private_file(path: Path) -> None:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise PermissionError("Runner control file must be root-only")


def require_journal(root: Path, storage_id: str) -> None:
    """Provision NEW storage with root:root mode 0700 and storage-id mode 0600.

    The marker contains the exact configured storage_id followed by a newline.
    Never initialize an existing or retained workspace implicitly.
    """
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise PermissionError("Runner journal must be a root-only directory")
    marker = root / "storage-id"
    require_private_file(marker)
    if marker.read_bytes() != (storage_id + "\n").encode("ascii"):
        raise PermissionError("Runner journal storage identity mismatch")


def require_private_pid1() -> None:
    # Linux reserves PROC_PID_INIT_INO for the initial (host) PID namespace.
    initial_pid_namespace = 0xEFFFFFFC
    if (os.getpid() != 1 or os.readlink("/proc/self") != "1"
            or os.stat("/proc/self/ns/pid").st_ino == initial_pid_namespace):
        raise PermissionError("Desktop supervisor requires PID 1 and its private proc namespace")


def fence_private_namespace(wait_monitors: Callable[[], None]) -> None:
    """Kill and reap every other visible process before recording a clean stop."""
    require_private_pid1()
    deadline = time.monotonic() + 45
    while True:
        pids = [int(path.name) for path in Path("/proc").iterdir() if path.name.isdigit() and path.name != "1"]
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The process exited during enumeration.
        # Command monitors must reap their own Popen children before PID 1
        # collects orphaned descendants, or their exit receipts can be wrong.
        wait_monitors()
        while True:
            try:
                child, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if child == 0:
                break
        remaining = [path.name for path in Path("/proc").iterdir() if path.name.isdigit() and path.name != "1"]
        if not remaining:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Desktop namespace did not drain")
        threading.Event().wait(.01)


def fence_guest_processes(uid: int = 10000, timeout: float = 10.0) -> None:
    """Kill and wait for every non-supervisor process running under guest UID."""
    self_pid = os.getpid()
    deadline = time.monotonic() + timeout
    while True:
        surviving: list[int] = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in (1, self_pid):
                continue
            try:
                status_text = (entry / "status").read_text()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            state = ""
            uids: set[int] = set()
            for line in status_text.splitlines():
                if line.startswith("State:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        state = parts[1]
                elif line.startswith("Uid:"):
                    for token in line.split()[1:4]:
                        try:
                            uids.add(int(token))
                        except ValueError:
                            pass
            if uid not in uids or state == "Z":
                continue
            surviving.append(pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        while True:
            try:
                child, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if child == 0:
                break
        if not surviving:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Guest UID {uid} processes survived reset fence")
        threading.Event().wait(0.01)


def shutdown_desktop(runtime: SlotRuntime, server: ThreadingHTTPServer) -> None:
    runtime.begin_draining()
    if runtime.preview is not None:
        runtime.preview.stop()
    server.server_close()
    identity = runtime.drain()
    deadline = time.monotonic() + 5

    def wait_monitors() -> None:
        while True:
            active = False
            for candidate in runtime._active_runtimes():
                with candidate.lock:
                    if candidate.monitoring:
                        active = True
                        break
            if not active:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Desktop command monitors did not drain")
            threading.Event().wait(.01)

    fence_private_namespace(wait_monitors)
    if identity is not None and runtime.desktop is not None:
        runtime.desktop.process = None
        runtime.desktop.mark_clean(identity)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=("shell", "desktop", "unified"))
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Runner supervisor requires container UID 0")
    os.umask(0o077)
    identity, slot = configured_input()
    authority = RunnerAuthority.load(Path("/etc/taskonaut/runner-authority.json"))
    root = Path("/var/lib/taskonaut-runtime")
    if slot is not None:
        if args.mode in {"desktop", "unified"}:
            require_private_pid1()
            if any(path.name.isdigit() and path.name != "1" for path in Path("/proc").iterdir()):
                raise PermissionError("Desktop namespace must initially contain only its supervisor")
        require_slot_capability()
        require_journal(root, slot.storage_id)
        runtime = SlotRuntime(slot, root, Path("/workspace"), Path("/home/taskonaut"), Path("/downloads"), mode=args.mode)
    else:
        assert identity is not None
        if args.mode in {"desktop", "unified"}:
            raise ValueError("Desktop requires prepared storage and explicit assignment")
        require_journal(root, identity.storage_id)
        runtime = Runtime(identity, args.mode, root, Path("/workspace"))
    server = make_server(runtime, authority)
    if isinstance(runtime, SlotRuntime) and runtime.desktop is not None:
        def stop(*_):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            shutdown_desktop(runtime, server)
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    server.serve_forever()


def make_server(runtime: Runtime | SlotRuntime, authority: RunnerAuthority, address: tuple[str, int] = ("0.0.0.0", 8080)) -> ThreadingHTTPServer:

    class Handler(BaseHTTPRequestHandler):
        def authenticated(self) -> bool:
            try:
                auth = self.headers.get_all("Authorization", [])
                identities = self.headers.get_all("X-Taskonaut-Runner-Identity", [])
                if len(auth) != 1 or len(identities) != 1 or not auth[0].startswith("Bearer "):
                    raise ValueError("Invalid authorization headers")
                self.auth_expiry = authority.verify(auth[0][7:])
                if isinstance(runtime, Runtime) and self.path in {"/assignment", "/assignment/read", "/reset"}:
                    raise ValueError("Bound runners have no assignment or reset endpoint")
                expected_identity = runtime.expected_digest(self.path) if isinstance(runtime, SlotRuntime) else identity_digest(runtime.identity)
                if not hmac.compare_digest(identities[0].encode(), expected_identity.encode()):
                    raise ValueError("Runner identity mismatch")
            except (ValueError, TypeError, UnicodeError, OSError, PermissionError):
                self.send_error(401)
                self.close_connection = True
                return False
            return True

        def do_POST(self) -> None:
            if not self.authenticated():
                return
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= size <= MAX_REQUEST:
                    raise ValueError("Invalid request size")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise TypeError("Invalid request")
                if time.time() >= self.auth_expiry:
                    raise PermissionError("Runner assertion expired before dispatch")
                result = runtime.dispatch(self.path, body)
                status = 200
            except UnknownCommand:
                status, result = 404, {"error": "unknown command"}
            except (ValueError, TypeError, KeyError, OSError, RuntimeError, PermissionError):
                status, result = 400, {"error": "Request rejected or outcome unavailable"}
            encoded = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_CONNECT(self) -> None:
            if not self.authenticated():
                return
            ports = {"/desktop/stream/control": 5900, "/desktop/stream/view": 5901}
            if runtime.mode not in {"desktop", "unified"} or self.path not in ports:
                self.send_error(404)
                return
            if (not isinstance(runtime, SlotRuntime) or runtime.desktop is None
                    or runtime.desktop.observe().status != "ready"):
                self.send_error(503)
                return
            try:
                with socket.create_connection(("127.0.0.1", ports[self.path]), timeout=5) as peer:
                    self.send_response(200, "Connection Established")
                    self.end_headers()
                    while True:
                        remaining = self.auth_expiry - time.time()
                        if remaining <= 0:
                            break
                        ready, _, _ = select.select([self.connection, peer], [], [], min(60, remaining))
                        if not ready:
                            break
                        for source in ready:
                            remaining = self.auth_expiry - time.time()
                            if remaining <= 0:
                                return
                            source.settimeout(remaining)
                            data = source.recv(65536)
                            if not data:
                                return
                            target = peer if source is self.connection else self.connection
                            target.settimeout(max(0.001, self.auth_expiry - time.time()))
                            target.sendall(data)
            except OSError:
                return  # A disconnected stream is closed, never retried.
            finally:
                self.close_connection = True

        def log_message(self, format: str, *args: Any) -> None:
            return  # Requests can contain command arguments; do not log them.

    return ThreadingHTTPServer(address, Handler)


if __name__ == "__main__":
    main()
