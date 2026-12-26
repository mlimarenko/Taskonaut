"""Owner-authored engineering terms; allowances never replace live authority."""

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Literal

from app.connector_outcomes import GoalEffect
from app.integrations.effects import OPERATION_EFFECTS
from app.mcp_tools import MCP_NAMES, is_catalog_request
from pydantic import MISSING, AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .acceptance_contracts import (
    DeliverableKind,
    DeliveryAcceptancePolicy,
    DeploymentAcceptancePolicy,
    GitAcceptancePolicy,
    OperationAcceptancePolicy,
    OwnerAcceptancePolicy,
    RequiredDeliverable,
    ReviewCompletion,
    RuntimeRequirement,
)

AcceptancePhase = Literal["source", "runtime", "runnable", "operation", "research"]
OPERATOR_VERIFICATION_PHASES = frozenset({"runtime", "runnable", "operation"})
# One truthful plan can exceed a terse chat message; the delivery objective and
# its source artifact share this single bound.
MAX_GOAL_OBJECTIVE_CHARS = 8000
Target = Annotated[str, Field(min_length=1, max_length=550, pattern=r"^(?:grant|workspace):[^\s]+$")]


def connector_goal_effect(operation: str, arguments: Mapping[str, object], effect: GoalEffect) -> GoalEffect:
    """Listing an MCP catalog does not invoke any of its tools."""
    if operation in MCP_NAMES and is_catalog_request(arguments):
        return "read"
    return effect


# The canonical result of each phase and the kinds a phase may declare.
# Research delivers a report; source a commit; runtime a commit, its artifact
# and the target observation; runnable additionally proves live execution;
# operation observes a resource that has no Git identity.
PHASE_DELIVERABLES: dict[str, tuple[DeliverableKind, ...]] = {
    "research": ("report",),
    "source": ("source_commit",),
    "runtime": ("source_commit", "artifact", "target_observation"),
    "runnable": ("source_commit", "artifact", "runnable"),
    "operation": ("target_observation",),
}
PHASE_DELIVERABLE_KINDS: dict[str, frozenset[DeliverableKind]] = {
    "research": frozenset({"report"}),
    "source": frozenset({"source_commit", "report", "merge_request"}),
    "runtime": frozenset({"source_commit", "report", "artifact", "target_observation", "merge_request"}),
    "runnable": frozenset({"source_commit", "report", "artifact", "target_observation", "runnable", "merge_request"}),
    "operation": frozenset({"report", "target_observation"}),
}

# These are host/session controls, not authority to act on another target.
GOAL_CONTROL_TOOLS = frozenset({
    "get_goal", "update_goal", "ask_user_question", "read_plan", "write_plan",
    "add_task", "update_task_status", "update_task_statuses", "remove_task",
    "add_subtask", "set_dependency", "get_available_tasks", "delegate_task",
    "spawn_agent", "wait_agent", "search_tools",
    "submit_acceptance_candidate",
})
WORKSPACE_TOOL_EFFECTS: dict[str, GoalEffect] = {
    "read_file": "read", "list_files": "read", "grep": "read",
    "code_outline": "read", "code_find_references": "read",
    "code_diagnostics": "read", "code_impact": "read",
    "write_file": "write", "edit_file": "write",
    "workspace_command": "write",
    # The browser is the session workspace's own surface: navigation and
    # observation are "read"; page input mutates the page, so it requires the
    # write allowance in addition to the browser policy's mutation gate.
    "browser_open": "read", "browser_read": "read", "browser_action": "write",
    "browser_assert": "read",
    # Evidence retention writes only session-owned artifacts.
    "save_artifact": "read",
}
# Unlisted mutations are refused even if a connector later adds them to its catalog.
CONNECTOR_WRITE_EFFECTS: dict[str, GoalEffect] = {
    **{name: rule.effect for name, rule in OPERATION_EFFECTS.items() if rule.goal_allowed},
    "slack_send": "publish", "slack_reply": "publish", "slack_edit_message": "write",
    "slack_delete_message": "delete", "slack_reaction": "write",
    "ssh_identity": "read", "ssh_service_status": "read", "ssh_journal": "read",
    "ssh_file_write": "write", "ssh_service_restart": "deploy",
    "kubernetes_get": "read", "kubernetes_list": "read", "kubernetes_logs": "read",
    "kubernetes_patch": "deploy",
    "api_read": "read", "api_write": "write",
}
# Infrastructure mutations reach an operator-admitted host, namespace or API prefix.
# Each requires every allowance it can produce; reads require only their own effect.
INFRASTRUCTURE_WRITE_ALLOWANCES: dict[str, frozenset[GoalEffect]] = {
    "ssh_file_write": frozenset({"write", "deploy"}),
    "ssh_service_restart": frozenset({"deploy"}),
    "kubernetes_patch": frozenset({"deploy"}),
    "api_write": frozenset({"write", "publish", "deploy", "delete"}),
}


class EngineeringGoalTerms(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    version: Literal[1]
    allowed_targets: tuple[Target, ...] = Field(max_length=100)
    allowed_effects: tuple[GoalEffect, ...] = Field(max_length=5)
    deadline: AwareDatetime | None
    acceptance_phase: AcceptancePhase
    acceptance_policy: OwnerAcceptancePolicy | None = None
    runtime_requirement: RuntimeRequirement | None = None
    deployment: DeploymentAcceptancePolicy | None = None
    operation: OperationAcceptancePolicy | None = None
    required_deliverables: tuple[RequiredDeliverable, ...] = Field(default=(), max_length=16)

    @field_validator("version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("Unsupported engineering goal contract version.")
        return value

    @model_validator(mode="before")
    @classmethod
    def default_deliverables(cls, value: object) -> object:
        """Absent or empty deliverables take the canonical phase defaults.

        Sealed historical contracts therefore keep their canonical result
        instead of leaving the settlement to invent one.
        """
        if not isinstance(value, dict) or value.get("required_deliverables"):
            return value
        phase = value.get("acceptance_phase")
        defaults = PHASE_DELIVERABLES.get(phase) if isinstance(phase, str) else None
        if defaults is None:
            return value
        return {**value, "required_deliverables": [{"kind": kind} for kind in defaults]}

    @model_validator(mode="after")
    def coherent_deliverables(self):
        codes = [deliverable.code for deliverable in self.required_deliverables]
        if len(set(codes)) != len(codes):
            raise ValueError("Required deliverable codes must be unique.")
        kinds = {deliverable.kind for deliverable in self.required_deliverables}
        if not set(PHASE_DELIVERABLES[self.acceptance_phase]) <= kinds:
            raise ValueError("A required canonical deliverable cannot be removed for this acceptance phase.")
        if kinds - PHASE_DELIVERABLE_KINDS[self.acceptance_phase]:
            raise ValueError("A required deliverable is not permissible for this acceptance phase.")
        targets = [
            name for name, value in (
                ("runtime_requirement", self.runtime_requirement),
                ("deployment", self.deployment),
                ("operation", self.operation),
            ) if value is not None
        ]
        if self.acceptance_phase == "operation":
            if targets != ["operation"]:
                raise ValueError("The operation phase requires exactly one operation requirement.")
        elif self.acceptance_phase in {"runtime", "runnable"}:
            if len(targets) != 1 or targets[0] == "operation":
                raise ValueError("A target phase requires exactly one runtime or deployment requirement.")
        elif targets:
            raise ValueError("Only a target acceptance phase may carry target requirements.")
        return self

    @property
    def review_completion(self) -> ReviewCompletion | None:
        if self.deployment is not None and self.deployment.review_completion is not MISSING:
            return self.deployment.review_completion
        return None

    @model_validator(mode="after")
    def review_completion_requires_runtime(self):
        if self.review_completion is not None:
            policy = self.acceptance_policy
            if (self.acceptance_phase != "runtime" or self.deadline is None
                    or not isinstance(policy, GitAcceptancePolicy) or policy.pipeline_source != "push"
                    or set(self.allowed_effects) != {"read", "write"}):
                raise ValueError("Review completion requires a deadline, runtime push checks and only read/write allowances.")
        return self

    @property
    def plays_push_checks(self) -> bool:
        if isinstance(self.acceptance_policy, DeliveryAcceptancePolicy):
            push = self.acceptance_policy.default_branch_push
            return push is not None and push.manual_check_jobs is not MISSING
        return False

    @model_validator(mode="after")
    def manual_check_jobs_require_deploy(self):
        if self.plays_push_checks and "deploy" not in self.allowed_effects:
            raise ValueError("Default-branch push manual check jobs require the explicit deploy effect.")
        return self

    @model_validator(mode="after")
    def review_return_requires_deadline_and_grant_effects(self):
        policy = self.acceptance_policy
        if isinstance(policy, DeliveryAcceptancePolicy) and policy.review_return is not None:
            if self.deadline is None or self.acceptance_phase != "source":
                raise ValueError("Review return requires a finite deadline and source acceptance.")
            if not {"read", "write", "publish"} <= set(self.allowed_effects):
                raise ValueError(
                    "Review return requires explicit read, write and publish allowances.")
        return self

    @field_validator("allowed_targets", "allowed_effects")
    @classmethod
    def unique_values(cls, values: tuple) -> tuple:
        if len(set(values)) != len(values) or any(not value.strip() or value != value.strip() for value in values):
            raise ValueError("Contract allowances must be unique, nonblank and trimmed.")
        return values

    def expired(self, at: datetime) -> bool:
        return self.deadline is not None and at >= self.deadline


class FolderDelivery(BaseModel):
    """Owner-configured defaults for an explicitly selected reviewed goal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    folder_id: str = Field(min_length=1, max_length=36)
    graph_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(strict=True, ge=1)
    terms: EngineeringGoalTerms

    @model_validator(mode="after")
    def reviewed_source(self):
        policy = self.terms.acceptance_policy
        if (not isinstance(policy, DeliveryAcceptancePolicy) or self.terms.acceptance_phase != "source"
                or not policy.expected_target_protected or self.terms.deadline is None
                or not {"read", "write", "publish"} <= set(self.terms.allowed_effects)
                or "delete" in self.terms.allowed_effects):
            raise ValueError("Folder delivery requires protected, time-bounded reviewed source terms.")
        if f"grant:{policy.grant_id}" not in self.terms.allowed_targets:
            raise ValueError("Folder delivery must include its GitLab grant in allowed targets.")
        return self


class GoalContractSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    generation: int = Field(ge=1)
    session_id: str = Field(min_length=1)
    objective: str = Field(min_length=1, max_length=MAX_GOAL_OBJECTIVE_CHARS)
    terms: EngineeringGoalTerms
