"""Credential-free GitLab bundle checkout into /workspace/<mount_dir>."""

import asyncio
import base64
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, JsonValue, field_validator
from pydantic_ai.exceptions import ToolFailed

from .agent_graph_isolation import _validate_git_ref_name, safe_mount_dir
from .models import Event
from .product_github_bootstrap import MAX_BUNDLE, git

_COMMIT_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")

GITLAB_CHECKOUT_INSTALL = r"""
import ctypes, errno, hashlib, json, os, pathlib, re, shutil, subprocess, sys, tempfile
data = json.loads(sys.argv[1])
root = pathlib.Path("/workspace")
rel = pathlib.PurePosixPath(data["mount_dir"])
if rel.is_absolute() or not rel.parts or any(p in {".", "..", ".git", ".taskonaut"} for p in rel.parts):
    raise ValueError("Invalid checkout directory.")
target = root.joinpath(*rel.parts)
if target != pathlib.Path(data["directory"]):
    raise ValueError("Checkout directory mismatch.")
bundle = pathlib.Path(data["bundle"])
if not re.fullmatch(r"/tmp/taskonaut-git-[0-9a-f]{32}\.bundle", str(bundle)):
    raise ValueError("Invalid repository bundle path.")
cursor = root
for part in rel.parts[:-1]:
    cursor = cursor / part
    if cursor.is_symlink():
        raise ValueError("The repository parent was redirected.")
    if not cursor.exists():
        cursor.mkdir(mode=0o755)
    elif not cursor.is_dir():
        raise ValueError("An existing parent path is not a directory.")
if target.parent.resolve() != target.parent:
    raise ValueError("The repository parent was redirected.")
def git(*args):
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
             "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"})
    return result.stdout.decode().strip()
def existing():
    if target.is_symlink() or not target.is_dir() or (target / ".git").is_symlink():
        raise ValueError("An existing repository path cannot be replaced.")
    if (target / ".git" / "taskonaut-bootstrap").read_text() != data["marker"]:
        raise ValueError("This checkout has different preparation provenance.")
    if git("-C", str(target), "config", "--get", "remote.origin.url") != data["url"]:
        raise ValueError("The checkout remote changed; it was not overwritten.")
    print(json.dumps(data["receipt"]))
if target.exists() or target.is_symlink():
    try:
        existing()
    finally:
        bundle.unlink(missing_ok=True)
else:
    if bundle.is_symlink():
        raise ValueError("Invalid repository bundle path.")
    if hashlib.sha256(bundle.read_bytes()).hexdigest() != data["bundle_sha256"]:
        raise ValueError("Repository transfer integrity check failed.")
    stage = pathlib.Path(tempfile.mkdtemp(prefix=".taskonaut-checkout-", dir=str(target.parent)))
    try:
        checkout = stage / "repo"
        git("clone", "--no-hardlinks", "--no-local", "--branch", data["branch"], str(bundle), str(checkout))
        if git("-C", str(checkout), "rev-parse", "HEAD") != data["commit"]:
            raise ValueError("Repository base changed during transfer.")
        git("-C", str(checkout), "remote", "set-url", "origin", data["url"])
        (checkout / ".git" / "taskonaut-bootstrap").write_text(data["marker"])
        libc = ctypes.CDLL(None, use_errno=True)
        if not hasattr(libc, "renameat2"):
            raise ValueError("Atomic no-replace checkout installation is unavailable.")
        libc.renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if libc.renameat2(-100, os.fsencode(checkout), -100, os.fsencode(target), 1):
            if ctypes.get_errno() != errno.EEXIST:
                raise OSError(ctypes.get_errno(), "Repository installation failed.")
        existing()
    finally:
        shutil.rmtree(stage)
        bundle.unlink(missing_ok=True)
"""


def _validate_base_url(base_url: str) -> str:
    if not base_url or base_url != base_url.strip() or _CONTROL_OR_SPACE.search(base_url):
        raise ValueError("base_url must be a non-empty HTTPS origin URL without whitespace.")
    parts = urlsplit(base_url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("base_url must be a credential-free https:// URL without query or fragment.")
    return base_url.rstrip("/")


def _validate_repository_path(repository: str) -> str:
    cleaned = repository.removesuffix(".git")
    if not cleaned or cleaned != cleaned.strip() or _CONTROL_OR_SPACE.search(cleaned):
        raise ValueError("repository must be a valid GitLab group/project path.")
    if cleaned.startswith("/") or cleaned.endswith("/") or "\\" in cleaned or "//" in cleaned:
        raise ValueError("repository must be a relative group/project path.")
    segments = cleaned.split("/")
    if len(segments) < 2 or any(seg in {"", ".", ".."} for seg in segments):
        raise ValueError("repository must contain at least namespace and project.")
    return cleaned


def gitlab_clone_url(base_url: str, repository: str) -> str:
    """Build a credential-free HTTPS GitLab clone URL from an explicit instance origin."""
    origin = _validate_base_url(base_url)
    repo_path = _validate_repository_path(repository)
    return f"{origin}/{repo_path}.git"


class GitLabCheckoutRequest(BaseModel):
    """Typed request for credential-free GitLab bundle checkout into /workspace/<mount_dir>."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    grant_id: str
    base_url: str
    repository: str
    ref: str
    mount_dir: str
    commit_sha: str | None = None

    @field_validator("grant_id")
    @classmethod
    def check_grant_id(cls, value: str) -> str:
        if not value or value != value.strip() or _CONTROL_OR_SPACE.search(value):
            raise ValueError("grant_id must be a non-empty identifier without whitespace.")
        return value

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, value: str) -> str:
        return _validate_base_url(value)

    @field_validator("repository")
    @classmethod
    def check_repository(cls, value: str) -> str:
        return _validate_repository_path(value)

    @field_validator("ref")
    @classmethod
    def check_ref(cls, value: str) -> str:
        return _validate_git_ref_name(value, "ref", allow_empty=False)

    @field_validator("mount_dir")
    @classmethod
    def check_mount_dir(cls, value: str) -> str:
        return safe_mount_dir(value)

    @field_validator("commit_sha")
    @classmethod
    def check_commit_sha(cls, value: str | None) -> str | None:
        if value is not None and not _COMMIT_SHA.fullmatch(value):
            raise ValueError("commit_sha must be a 40- or 64-character lowercase hex digest.")
        return value

    @property
    def directory(self) -> str:
        return f"/workspace/{self.mount_dir}"


class GitLabCheckoutReceipt(BaseModel):
    """Pinned checkout receipt suitable for Event(kind='workspace_repo_checkout')."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["gitlab"] = "gitlab"
    grant_id: str
    repository: str
    ref: str
    commit: str
    mount_dir: str
    directory: str
    bundle_sha256: str


async def fetch_gitlab_bundle(
    url: str, branch: str, commit: str, token: str, destination: Path,
) -> bytes:
    """Fetch a single commit into a credential-free Git bundle using HTTP Basic oauth2 auth."""
    if not _COMMIT_SHA.fullmatch(commit):
        raise ValueError("commit must be a 40- or 64-character lowercase hex digest.")
    environment = {key: os.environ[key] for key in ("PATH", "SSL_CERT_FILE", "SSL_CERT_DIR") if key in os.environ}
    environment.update({
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "GIT_CONFIG_COUNT": "3" if token else "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "http.followRedirects",
        "GIT_CONFIG_VALUE_1": "false",
    })
    if token:
        encoded = base64.b64encode(("oauth2:" + token).encode()).decode()
        environment.update({
            "GIT_CONFIG_KEY_2": "http.extraHeader",
            "GIT_CONFIG_VALUE_2": "Authorization: Basic " + encoded,
        })
    with tempfile.TemporaryDirectory(prefix="taskonaut-gitlab-source-") as temporary:
        root = Path(temporary)

        def directory_size() -> int:
            size = 0
            for path in root.rglob("*"):
                try:
                    if path.is_file():
                        size += path.stat().st_size
                except FileNotFoundError:
                    pass
            return size

        await git(["init", "--bare", "."], root, environment)
        task = asyncio.create_task(git(["fetch", "--no-tags", url, commit], root, environment))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.5)
                if await asyncio.to_thread(directory_size) > MAX_BUNDLE:
                    raise ValueError(
                        "Repository history exceeds the 128 MiB bootstrap budget; select a validated environment."
                    )
            await task
            await git(["update-ref", "refs/heads/" + branch, commit], root, environment)
            await git(["bundle", "create", str(destination), "--branches"], root, environment)
            if destination.stat().st_size > MAX_BUNDLE:
                raise ValueError("Repository bundle exceeds the bootstrap budget.")
            return await asyncio.to_thread(destination.read_bytes)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def checkout_event_identity(session_id: str, turn_id: str, receipt: GitLabCheckoutReceipt) -> str:
    """Return a deterministic Event.identity for Event(kind='workspace_repo_checkout')."""
    digest = hashlib.sha256(
        json.dumps(
            {
                "session_id": session_id,
                "turn_id": turn_id,
                "provider": receipt.provider,
                "grant_id": receipt.grant_id,
                "repository": receipt.repository,
                "mount_dir": receipt.mount_dir,
                "commit": receipt.commit,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return f"workspace-repo-checkout:{digest}"


def build_checkout_event(
    session_id: str,
    turn_id: str,
    receipt: GitLabCheckoutReceipt,
    *,
    seal: Callable[[dict[str, Any]], str] | None = None,
) -> Event:
    """Build an Event(kind='workspace_repo_checkout') row ready to append to the session."""
    payload = receipt.model_dump(mode="json")
    content = seal(payload) if seal is not None else json.dumps(payload, sort_keys=True)
    return Event(
        session_id=session_id,
        turn_id=turn_id,
        kind="workspace_repo_checkout",
        identity=checkout_event_identity(session_id, turn_id, receipt),
        content=content,
    )


async def gitlab_checkout(
    workspace: Any,
    request: GitLabCheckoutRequest,
    *,
    token: str,
    commit_sha: str,
    marker: str,
    fetch_fn: Callable[[str, str, str, str, Path], Awaitable[bytes]] = fetch_gitlab_bundle,
    authorize_fn: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, JsonValue]:
    """Install a credential-free GitLab bundle into /workspace/<mount_dir> and verify its receipt."""
    if not _COMMIT_SHA.fullmatch(commit_sha):
        raise ValueError("commit_sha must be a 40- or 64-character lowercase hex digest.")
    if request.commit_sha is not None and request.commit_sha != commit_sha:
        raise ToolFailed("Resolved GitLab commit differs from the pinned commit_sha.")
    url = gitlab_clone_url(request.base_url, request.repository)
    branch = "taskonaut-checkout/" + commit_sha[:16]
    if authorize_fn is not None:
        await authorize_fn()
    with tempfile.TemporaryDirectory(prefix="taskonaut-gitlab-checkout-") as temporary:
        bundle = await fetch_fn(url, branch, commit_sha, token, Path(temporary) / "source.bundle")
    if authorize_fn is not None:
        await authorize_fn()
    bundle_sha256 = hashlib.sha256(bundle).hexdigest()
    receipt = GitLabCheckoutReceipt(
        grant_id=request.grant_id,
        repository=request.repository,
        ref=request.ref,
        commit=commit_sha,
        mount_dir=request.mount_dir,
        directory=request.directory,
        bundle_sha256=bundle_sha256,
    ).model_dump(mode="json")
    remote = "/tmp/taskonaut-git-" + uuid4().hex + ".bundle"
    await workspace.write_bytes(remote, bundle)
    command = [
        "python3", "-I", "-c", GITLAB_CHECKOUT_INSTALL,
        json.dumps({
            "mount_dir": request.mount_dir,
            "directory": request.directory,
            "bundle": remote,
            "bundle_sha256": bundle_sha256,
            "marker": marker,
            "branch": branch,
            "commit": commit_sha,
            "url": url,
            "receipt": receipt,
        }),
    ]
    result = await workspace.run(command, timeout=240)
    if result.exit_code:
        raise ToolFailed("Checkout did not complete; existing work was not replaced.")
    if json.loads(result.stdout) != receipt:
        raise ToolFailed("The installed checkout receipt differs from the selected repository and commit.")
    if authorize_fn is not None:
        await authorize_fn()
    return receipt
