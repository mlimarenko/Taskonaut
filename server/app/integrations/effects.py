"""Mutation policy shared by the tool catalog, goals and durable dispatch."""

from dataclasses import dataclass

from ..connector_outcomes import GoalEffect


@dataclass(frozen=True, slots=True)
class OperationEffect:
    effect: GoalEffect
    # A missing read requires manual reconciliation. A read alone does not
    # authorize automatic recovery by the tool descriptor.
    reconciliation_read: str | None
    reconciliation: bool = True
    high_risk: bool = False
    goal_allowed: bool = False


OPERATION_EFFECTS = {
    "gitlab_play_push_job": OperationEffect("deploy", "gitlab_job", reconciliation=False, goal_allowed=True),
    "gitlab_play_review_job": OperationEffect("deploy", "gitlab_job", goal_allowed=True),
    "gitlab_refresh_merge_request": OperationEffect("write", "gitlab_merge_request", goal_allowed=True),
    "gitlab_create_commit": OperationEffect("write", "gitlab_repository_branch", goal_allowed=True),
    "gitlab_remediation_commit": OperationEffect("write", "gitlab_repository_branch"),
    "gitlab_create_merge_request": OperationEffect("publish", "gitlab_merge_request", goal_allowed=True),
    "gitlab_remediation_merge_request": OperationEffect("publish", "gitlab_merge_request"),
    "gitlab_update_merge_request": OperationEffect("write", "gitlab_merge_request", goal_allowed=True),
    "gitlab_comment_merge_request": OperationEffect("publish", "gitlab_merge_request", goal_allowed=True),
    "gitlab_close_merge_request": OperationEffect("write", "gitlab_merge_request", goal_allowed=True),
    "gitlab_delete_repository_branch": OperationEffect("write", "gitlab_repository_branch", high_risk=True, goal_allowed=True),
    "gitlab_merge_merge_request": OperationEffect("publish", "gitlab_merge_request", high_risk=True, goal_allowed=True),
    "gitlab_create_release": OperationEffect("publish", "gitlab_release", high_risk=True, goal_allowed=True),
    "gitlab_api_write": OperationEffect("write", "gitlab_api_read", high_risk=True, goal_allowed=True),
    "youtrack_article_create": OperationEffect("write", "youtrack_article_read", goal_allowed=True),
    "youtrack_article_update": OperationEffect("write", "youtrack_article_read", goal_allowed=True),
    "youtrack_issue_create": OperationEffect("write", "youtrack_issue_read", goal_allowed=True),
    "youtrack_issue_update": OperationEffect("write", "youtrack_issue_read", goal_allowed=True),
    "youtrack_issue_comment": OperationEffect("publish", "youtrack_issue_read", goal_allowed=True),
    "youtrack_issue_find_or_create": OperationEffect("write", "youtrack_issue_read", goal_allowed=True),
    "youtrack_issue_claim": OperationEffect("write", None, reconciliation=False, goal_allowed=True),
    "youtrack_issue_stop": OperationEffect("write", "youtrack_issue_read", reconciliation=False, goal_allowed=True),
    "youtrack_issue_settle": OperationEffect("write", None, reconciliation=False, goal_allowed=True),
    "youtrack_issue_close_duplicate": OperationEffect("write", None, reconciliation=False, goal_allowed=True),
    "sonarqube_quality_gate_select": OperationEffect("write", "sonarqube_project_status", goal_allowed=True),
    "sonarqube_project_exclusions_set": OperationEffect("write", "sonarqube_project_status", goal_allowed=True),
    "sonarqube_issue_comment": OperationEffect("write", "sonarqube_project_status", goal_allowed=True),
    "sonarqube_issue_transition": OperationEffect("write", "sonarqube_project_status", goal_allowed=True),
}
