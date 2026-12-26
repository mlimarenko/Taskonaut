"""Exact resource identities for provider writes sharing an account grant."""

import hashlib
import json
import re
from typing import Any

RESOURCE_CLAIM_PROVIDERS = frozenset({"gitlab", "youtrack"})

# Only an explicit numeric project ID is an unambiguous provider identity. A
# namespace path can alias the same project, so it keeps the grant-wide fence
# rather than creating a second, non-conflicting key for one project.
_GITLAB_PROJECT = re.compile(r"^[1-9][0-9]*$")
_GITLAB_REF = re.compile(r"^[^\s\x00-\x1f\x7f]+$")
_GITLAB_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_YOUTRACK_ID = re.compile(r"(?:0|[1-9][0-9]*)-(?:0|[1-9][0-9]*)")
_YOUTRACK_READABLE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:-A)?-[0-9]+")
_MERGE_REQUEST_OPERATIONS = frozenset({
    "gitlab_update_merge_request", "gitlab_comment_merge_request",
    "gitlab_close_merge_request", "gitlab_merge_merge_request",
})


def gitlab_project_id(value: object) -> str | None:
    """Return one exact positive decimal GitLab project ID, never an alias or path."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if (not isinstance(value, str) or not value or len(value) > 512
            or _GITLAB_PROJECT.fullmatch(value) is None):
        return None
    return value


def _gitlab_ref(value: object, *, maximum: int) -> str | None:
    if (not isinstance(value, str) or not value or len(value) > maximum
            or _GITLAB_REF.fullmatch(value) is None or "\\" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        return None
    return value


def _gitlab_claim_target(grant_id: str, kind: str, *parts: str) -> str:
    key = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return f"grant:{grant_id}:gitlab-{kind}:" + hashlib.sha256(key.encode()).hexdigest()


def connector_claim_target(
    name: str, args: dict[str, Any], *, grant_id: str | None, provider: str,
) -> str:
    """The canonical target one connector write actually serialises.

    Operations without an unambiguous resource keep the account-wide fence.
    The engineering contract still checks the grant separately.
    """
    base = f"grant:{grant_id}"
    if provider == "youtrack" and grant_id:
        from app.integrations.youtrack import WORK_OPERATIONS

        # An exact existing issue selection only reads and confirms that issue, so
        # its exact numeric or readable key can share the per-issue fence. Writes
        # use only the canonical internal ID; discovery or creation serializes
        # per project because one search phrase can match another search's issue.
        if name == "youtrack_issue_find_or_create":
            issue = args.get("issue_id")
            if isinstance(issue, str) and (
                _YOUTRACK_ID.fullmatch(issue) or _YOUTRACK_READABLE.fullmatch(issue)
            ):
                return f"{base}:youtrack-issue:{issue}"
            project = args.get("project")
            if isinstance(project, str) and _YOUTRACK_ID.fullmatch(project):
                return f"{base}:youtrack-project:{project}"
        elif name in WORK_OPERATIONS:
            # A readable key is a mutable alias, so real holder transitions
            # narrow only on the canonical internal issue ID.
            issue = args.get("issue_id")
            if isinstance(issue, str) and _YOUTRACK_ID.fullmatch(issue):
                return f"{base}:youtrack-issue:{issue}"
    if provider != "gitlab" or not grant_id:
        return base
    project = gitlab_project_id(args.get("project_id"))
    if project is None:
        return base
    if name == "gitlab_create_commit":
        branch = _gitlab_ref(args.get("branch"), maximum=1024)
        if branch is not None:
            return _gitlab_claim_target(grant_id, "branch", project, branch)
        # A first commit derives its isolated branch after admission. Identical
        # retries still share one target, while another change from the same
        # base is a different future branch and may proceed in parallel.
        from ..target_claims import inputs_digest

        digest = inputs_digest(name, args, grant_id=grant_id)
        start_sha = args.get("start_sha")
        start = start_sha if isinstance(start_sha, str) and _GITLAB_SHA.fullmatch(start_sha) else ""
        return _gitlab_claim_target(grant_id, "commit-base", project, start, digest)
    if name in {"gitlab_create_merge_request", "gitlab_refresh_merge_request"}:
        source = _gitlab_ref(args.get("source_branch"), maximum=1024)
        return base if source is None else _gitlab_claim_target(grant_id, "branch", project, source)
    if name == "gitlab_delete_repository_branch":
        branch = _gitlab_ref(args.get("branch"), maximum=1024)
        return base if branch is None else _gitlab_claim_target(grant_id, "branch", project, branch)
    if name == "gitlab_play_push_job":
        job = args.get("job_id")
        return _gitlab_claim_target(grant_id, "job", project, str(job)) if type(job) is int and job > 0 else base
    if name in _MERGE_REQUEST_OPERATIONS:
        iid = args.get("iid")
        return _gitlab_claim_target(grant_id, "merge-request", project, str(iid)) if (
            type(iid) is int and iid > 0
        ) else base
    return base
