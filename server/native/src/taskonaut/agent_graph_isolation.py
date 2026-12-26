"""Isolation contracts and handoff validation for isolated_branch sub-workflows."""

import hashlib
import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_COMMIT_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")
_GIT_REF_FORBIDDEN = re.compile(r"[~^:?*\[\\]")
_SEGMENT_SANITIZE = re.compile(r"[^a-z0-9-]+")
_RESERVED_MOUNT_SEGMENTS = frozenset({".", "..", ".git", ".taskonaut"})


def _validate_git_ref_name(value: str, label: str, *, allow_empty: bool = False) -> str:
    if allow_empty and value == "":
        return value
    if not value:
        raise ValueError(f"{label} must not be empty.")
    if value != value.strip() or _CONTROL_OR_SPACE.search(value):
        raise ValueError(f"{label} must not contain whitespace or control characters.")
    if (
        value.startswith(("/", "-"))
        or value.endswith(("/", ".", ".lock"))
        or "//" in value
        or ".." in value
        or "@{" in value
        or _GIT_REF_FORBIDDEN.search(value)
    ):
        raise ValueError(f"{label} is not a valid git ref name.")
    for segment in value.split("/"):
        if not segment or segment in {".", ".."} or segment.startswith(".") or segment.endswith(".lock"):
            raise ValueError(f"{label} contains an invalid git ref segment.")
    return value


def safe_mount_dir(value: str) -> str:
    """Validate a safe relative mount directory under /workspace."""
    if not isinstance(value, str) or not value:
        raise ValueError("mount_dir must be a non-empty relative path.")
    if _CONTROL_OR_SPACE.search(value):
        raise ValueError("mount_dir must not contain whitespace or control characters.")
    if value.startswith("/") or value.endswith("/") or "\\" in value:
        raise ValueError("mount_dir must be a relative POSIX path without leading or trailing slashes.")
    if "//" in value:
        raise ValueError("mount_dir must not contain empty path segments.")
    raw_parts = value.split("/")
    for part in raw_parts:
        if part in _RESERVED_MOUNT_SEGMENTS or part == "":
            raise ValueError(f"mount_dir contains forbidden path segment {part!r}.")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or not parsed.parts:
        raise ValueError("mount_dir must be a relative path.")
    return parsed.as_posix()


def _validate_safe_token(value: str, label: str) -> str:
    if not value or value != value.strip() or _CONTROL_OR_SPACE.search(value):
        raise ValueError(f"{label} must be a non-empty string without whitespace or control characters.")
    return value


def _sanitize_ref_segment(raw: str, *, max_length: int = 32) -> str:
    cleaned = _SEGMENT_SANITIZE.sub("-", raw.lower()).strip("-")
    if not cleaned:
        cleaned = hashlib.sha256(raw.encode()).hexdigest()[:12]
    return cleaned[:max_length].rstrip("-") or hashlib.sha256(raw.encode()).hexdigest()[:12]


class WorkspaceIsolationConfig(BaseModel):
    """Per-node or per-workflow git branch isolation and merge configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_ref: str = ""
    branch_prefix: str = "taskonaut"
    merge_strategy: Literal["none", "parent_worktree", "stacked_mr"] = "none"

    @field_validator("base_ref")
    @classmethod
    def check_base_ref(cls, value: str) -> str:
        return _validate_git_ref_name(value, "base_ref", allow_empty=True)

    @field_validator("branch_prefix")
    @classmethod
    def check_branch_prefix(cls, value: str) -> str:
        return _validate_git_ref_name(value, "branch_prefix", allow_empty=False)


class WorkspaceRepoAttachment(BaseModel):
    """Explicit repository attachment mounted into /workspace/<mount_dir>."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["github", "gitlab"]
    grant_id: str
    repository: str
    ref: str
    mount_dir: str

    @field_validator("grant_id")
    @classmethod
    def check_grant_id(cls, value: str) -> str:
        return _validate_safe_token(value, "grant_id")

    @field_validator("repository")
    @classmethod
    def check_repository(cls, value: str) -> str:
        cleaned = _validate_safe_token(value, "repository")
        if cleaned.startswith("/") or cleaned.endswith("/") or "\\" in cleaned or "//" in cleaned:
            raise ValueError("repository must be a valid owner/repository path.")
        parts = cleaned.split("/")
        if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("repository must include at least namespace and project.")
        return cleaned

    @field_validator("ref")
    @classmethod
    def check_ref(cls, value: str) -> str:
        return _validate_git_ref_name(value, "ref", allow_empty=False)

    @field_validator("mount_dir")
    @classmethod
    def check_mount_dir(cls, value: str) -> str:
        return safe_mount_dir(value)


class IsolatedBranchHandoff(BaseModel):
    """Validated handoff payload produced by an isolated_branch fan-out item."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    branch: str
    head_sha: str = Field(pattern=_COMMIT_SHA.pattern)
    base_sha: str | None = Field(default=None, pattern=_COMMIT_SHA.pattern)
    ordinal: int | None = Field(default=None, ge=0, strict=True)

    @field_validator("branch")
    @classmethod
    def check_branch(cls, value: str) -> str:
        return _validate_git_ref_name(value, "branch", allow_empty=False)


def isolated_branch_name(
    run_id: str, node_id: str, ordinal: int, *, prefix: str = "taskonaut",
) -> str:
    """Return a deterministic, collision-free git branch name for a fan-out item."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string.")
    if not isinstance(node_id, str) or not node_id.strip():
        raise ValueError("node_id must be a non-empty string.")
    if type(ordinal) is not int or ordinal < 0:
        raise ValueError("ordinal must be a non-negative integer.")
    clean_prefix = _validate_git_ref_name(prefix, "prefix", allow_empty=False)
    run_seg = _sanitize_ref_segment(run_id, max_length=24)
    node_seg = _sanitize_ref_segment(node_id, max_length=24)
    digest = hashlib.sha256(f"{run_id}\x00{node_id}\x00{ordinal}".encode()).hexdigest()[:8]
    candidate = f"{clean_prefix}/{run_seg}/{node_seg}-{ordinal}-{digest}"
    return _validate_git_ref_name(candidate, "branch", allow_empty=False)


def validate_isolated_branch_handoff(
    payload: Mapping[str, Any] | IsolatedBranchHandoff,
    *,
    expected_prefix: str | None = None,
) -> IsolatedBranchHandoff:
    """Validate one isolated_branch handoff payload (branch, head_sha)."""
    handoff = (
        payload
        if isinstance(payload, IsolatedBranchHandoff)
        else IsolatedBranchHandoff.model_validate(payload)
    )
    if expected_prefix is not None:
        clean_prefix = _validate_git_ref_name(expected_prefix, "expected_prefix", allow_empty=False)
        if not handoff.branch.startswith(f"{clean_prefix}/"):
            raise ValueError(f"handoff branch must start with {clean_prefix}/.")
    return handoff


def validate_isolated_branch_fanout(
    items: Sequence[Mapping[str, Any] | IsolatedBranchHandoff],
    *,
    expected_prefix: str | None = None,
) -> list[IsolatedBranchHandoff]:
    """Validate parallel isolated_branch fan-out handoffs and forbid duplicate branches/ordinals."""
    validated: list[IsolatedBranchHandoff] = []
    seen_branches: set[str] = set()
    seen_ordinals: set[int] = set()
    for item in items:
        handoff = validate_isolated_branch_handoff(item, expected_prefix=expected_prefix)
        if handoff.branch in seen_branches:
            raise ValueError(f"Duplicate isolated branch handoff: {handoff.branch}")
        seen_branches.add(handoff.branch)
        if handoff.ordinal is not None:
            if handoff.ordinal in seen_ordinals:
                raise ValueError(f"Duplicate isolated branch ordinal: {handoff.ordinal}")
            seen_ordinals.add(handoff.ordinal)
        validated.append(handoff)
    return validated


def validate_synthesis_handoffs(
    handoffs: Sequence[Mapping[str, Any] | IsolatedBranchHandoff],
    *,
    expected_prefix: str | None = None,
    require_non_empty: bool = True,
) -> list[IsolatedBranchHandoff]:
    """Validate the handoff list supplied to a synthesis node."""
    validated = validate_isolated_branch_fanout(handoffs, expected_prefix=expected_prefix)
    if require_non_empty and not validated:
        raise ValueError("Synthesis requires at least one isolated_branch handoff.")
    return validated
