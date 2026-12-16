"""Host-authored capability descriptors for connector and native operations.

Each descriptor binds:
- identity: canonical operation name, provider, argument schema
- authorization & classification: effect (read/write/publish/deploy/delete), risk level
- execution policy: approval requirement, replayability, reconciliation, timeouts, byte limits
- backwards compatibility: behaves as a 4-tuple (provider, write, schema, description)
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal, Self

from pydantic import BaseModel

GoalEffect = Literal["read", "write", "publish", "deploy", "delete"]
RiskLevel = Literal["low", "medium", "high", "critical"]
ApprovalRequirement = Literal["always", "never", "connection"]

# Specific effect classifications for mutations. Reads always have effect="read".
KNOWN_EFFECTS: dict[str, GoalEffect] = {
    "gitlab_create_commit": "write",
    "gitlab_remediation_commit": "write",
    "gitlab_api_write": "write",
    "gitlab_create_merge_request": "publish",
    "gitlab_remediation_merge_request": "publish",
    "gitlab_update_merge_request": "write",
    "gitlab_comment_merge_request": "publish",
    "gitlab_merge_merge_request": "publish",
    "gitlab_create_release": "publish",
    "youtrack_article_create": "write",
    "youtrack_article_update": "write",
    "youtrack_issue_create": "write",
    "youtrack_issue_update": "write",
    "youtrack_issue_comment": "publish",
    "youtrack_issue_find_or_create": "write",
    "youtrack_issue_claim": "write",
    "youtrack_issue_stop": "write",
    "youtrack_issue_settle": "write",
    "youtrack_issue_close_duplicate": "write",
    "slack_send": "publish",
    "slack_reply": "publish",
    "slack_edit_message": "write",
    "slack_delete_message": "delete",
    "slack_reaction": "write",
    "github_create_pull_request": "publish",
    "github_update_pull_request": "write",
    "github_comment_pull_request": "publish",
    "github_request_pull_request_write_access": "write",
    "github_update_ruleset_reviewers": "write",
    "github_create_commit": "write",
    "linear_comment": "publish",
    "linear_create_issue": "write",
    "linear_update_issue": "write",
    "notion_append": "write",
    "ssh_file_write": "write",
    "ssh_service_restart": "deploy",
    "kubernetes_patch": "deploy",
    "api_write": "write",
}

RECONCILIATION_OPERATIONS = frozenset({
    "gitlab_play_review_job",
    "gitlab_create_commit",
    "gitlab_remediation_commit",
    "gitlab_create_merge_request",
    "gitlab_remediation_merge_request",
    "gitlab_update_merge_request",
    "gitlab_comment_merge_request",
    "gitlab_merge_merge_request",
    "gitlab_create_release",
    "gitlab_api_write",
    "youtrack_article_create",
    "youtrack_article_update",
    "youtrack_issue_create",
    "youtrack_issue_update",
    "youtrack_issue_comment",
    "youtrack_issue_find_or_create",
    "ssh_file_write",
    "ssh_service_restart",
    "kubernetes_patch",
    "api_write",
})

HIGH_RISK_OPERATIONS = frozenset({
    "gitlab_merge_merge_request",
    "gitlab_create_release",
    "github_update_ruleset_reviewers",
    "gitlab_api_write",
    "slack_delete_message",
    "ssh_file_write",
    "ssh_service_restart",
    "kubernetes_patch",
    "api_write",
})

PROHIBITED_OPERATIONS = frozenset({
    "merge_pull_request",
    "delete_repository",
    "delete_file",
    "pull_request_review_write",
    "create_and_submit_pull_request_review",
})


class CapabilityDescriptor(tuple):
    """Host-authored descriptor for an operation.

    Unpacks as (provider, write, schema, description) for full compatibility
    with existing callers while exposing strongly-typed capability attributes.
    """

    provider: str
    write: bool
    schema: type[BaseModel]
    description: str
    operation: str
    effect: GoalEffect
    risk: RiskLevel
    approval: ApprovalRequirement
    replayable: bool
    reconciliation: bool
    timeout_seconds: float
    max_bytes: int
    remote_inference: bool
    inference_classification: Literal["mechanical", "inference", "unknown"]

    def __new__(
        cls,
        provider: str,
        write: bool,
        schema: type[BaseModel],
        description: str,
        *,
        operation: str,
        effect: GoalEffect | None = None,
        risk: RiskLevel | None = None,
        approval: ApprovalRequirement | None = None,
        replayable: bool | None = None,
        reconciliation: bool | None = None,
        timeout_seconds: float = 45.0,
        max_bytes: int = 2 * 1024 * 1024,
        remote_inference: bool | None = None,
    ) -> Self:
        eff: GoalEffect = effect or (KNOWN_EFFECTS.get(operation, "write" if write else "read"))
        w = eff != "read"
        r: RiskLevel = risk or (
            "critical" if operation in PROHIBITED_OPERATIONS else
            "high" if operation in HIGH_RISK_OPERATIONS else
            "medium" if w else "low"
        )
        app: ApprovalRequirement = approval or (
            "always" if r == "critical" else
            "never" if eff == "read" else "connection"
        )
        rep = (eff == "read") if replayable is None else bool(replayable)
        rec = (operation in RECONCILIATION_OPERATIONS) if reconciliation is None else bool(reconciliation)

        inst = super().__new__(cls, (provider, w, schema, description))
        inst.provider = provider
        inst.write = w
        inst.schema = schema
        inst.description = description
        inst.operation = operation
        inst.effect = eff
        inst.risk = r
        inst.approval = app
        inst.replayable = rep
        inst.reconciliation = rec
        inst.timeout_seconds = float(timeout_seconds)
        inst.max_bytes = int(max_bytes)
        if remote_inference is not None and type(remote_inference) is not bool:
            raise TypeError("remote_inference must be a bool or None")
        inst.inference_classification = (
            "unknown" if remote_inference is None else "inference" if remote_inference else "mechanical"
        )
        # Existing deterministic consumers use this boolean as a refusal fence.
        # Unknown is deliberately unsafe, not evidence of inference or free usage.
        inst.remote_inference = remote_inference is not False
        return inst

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "provider": self.provider,
            "write": self.write,
            "effect": self.effect,
            "risk": self.risk,
            "approval": self.approval,
            "replayable": self.replayable,
            "reconciliation": self.reconciliation,
            "timeout_seconds": self.timeout_seconds,
            "max_bytes": self.max_bytes,
            "inference_classification": self.inference_classification,
        }

    def authority_digest(self) -> str:
        """Bind admission to this operation's schema and execution policy."""
        value = {**self.as_dict(), "remote_inference": self.remote_inference,
                 "schema": self.schema.model_json_schema()}
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def build_descriptor(name: str, spec: tuple) -> CapabilityDescriptor:
    if isinstance(spec, CapabilityDescriptor):
        return spec
    provider, write, schema, description = spec[:4]
    return CapabilityDescriptor(
        provider, write, schema, description, operation=name,
    )


def descriptor_for(name: str, tools: dict[str, Any] | None = None) -> CapabilityDescriptor | None:
    """Find the host-authored capability descriptor by exact or connection-scoped name."""
    if tools is None:
        from .connectors import TOOLS
        tools = TOOLS
    spec = tools.get(name)
    if spec is not None:
        return build_descriptor(name, spec)
    # Strip connection prefix (e.g. gitlab_b5400c9d_projects -> gitlab_projects)
    match = re.match(r"^([a-z]+)_[a-z0-9]{8}_(.*)$", name)
    if match:
        provider, suffix = match.group(1), match.group(2)
        candidate = f"{provider}_{suffix}"
        spec = tools.get(candidate)
        if spec is not None:
            return build_descriptor(candidate, spec)
        # Some tools might not have provider_ prefix in TOOLS (e.g. notion_page vs page)
        spec = tools.get(suffix)
        if spec is not None:
            return build_descriptor(suffix, spec)
    return None
