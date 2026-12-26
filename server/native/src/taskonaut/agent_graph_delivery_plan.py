"""Validated target and objective from an approved delivery artifact."""

from pydantic import BaseModel, ConfigDict, Field

from .acceptance_contracts import CommitSHA
from .agent_graph_contracts import GraphContract
from .goal_contracts import MAX_GOAL_OBJECTIVE_CHARS


class DeliveryPlan(GraphContract):
    project_id: str = Field(strict=True, pattern=r"^[1-9][0-9]*$", max_length=20)
    target_branch: str = Field(strict=True, min_length=1, max_length=255, pattern=r"^\S+$")
    base_sha: CommitSHA
    objective: str = Field(strict=True, min_length=1, max_length=MAX_GOAL_OBJECTIVE_CHARS)
    single_commit_paths: list[str] | None = Field(default=None, min_length=1, max_length=20)


class DeliveryStatement(BaseModel):
    model_config = ConfigDict(extra="ignore")
    project_id: str = Field(strict=True, pattern=r"^[1-9][0-9]*$", max_length=20)
    target_branch: str = Field(strict=True, min_length=1, max_length=255, pattern=r"^\S+$")
    base_sha: CommitSHA


def approved_delivery_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_GOAL_OBJECTIVE_CHARS:
        raise PermissionError("Terminal delivery requires bounded nonempty text evidence.")
    return value


def approved_delivery_plan(
    value: object, project_id: str | None, target_branch: str | None, *, statement: object = None,
) -> DeliveryPlan:
    if not isinstance(value, str):
        raise PermissionError("The approved delivery plan must be JSON text.")
    try:
        plan = DeliveryPlan.model_validate_json(value)
    except ValueError:
        raise PermissionError("The approved delivery plan is invalid.") from None
    paths = plan.single_commit_paths
    if paths is not None and (len(set(paths)) != len(paths) or any(not path.strip() for path in paths)):
        raise PermissionError("The approved single commit requires distinct file paths.")
    if project_id is None and statement is None:
        raise PermissionError("The approved delivery statement is unavailable.")
    if not plan.objective.strip() or (
        project_id is not None and (plan.project_id, plan.target_branch) != (project_id, target_branch)
    ):
        raise PermissionError("The approved delivery plan does not match the authorized target.")
    if statement is not None:
        _validate_delivery_statement(plan, statement)
    return plan


def _validate_delivery_statement(plan: DeliveryPlan, statement: object) -> None:
    try:
        scope = DeliveryStatement.model_validate_json(statement) if isinstance(statement, str) else DeliveryStatement.model_validate(statement)
    except ValueError:
        raise PermissionError("The approved delivery statement is invalid.") from None
    if (scope.project_id, scope.target_branch, scope.base_sha) != (
        plan.project_id, plan.target_branch, plan.base_sha,
    ):
        raise PermissionError("The delivery plan does not match the approved statement.")
