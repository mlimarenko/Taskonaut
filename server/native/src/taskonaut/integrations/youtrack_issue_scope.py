"""Admission and predispatch checks for one explicitly selected YouTrack issue."""

from typing import Any

from app.capabilities import descriptor_for

from ..agent_graph_contracts import (
    AgentNode,
    ConditionNode,
    DecisionNode,
    DeterministicNode,
    GraphNode,
    QuestionWait,
    WaitNode,
    YouTrackIssueScope,
)
from ..connection_policy import ConnectionPolicy
from ..contracts import Grant


def compatible_issue_node(node: GraphNode, scope: YouTrackIssueScope | None) -> bool:
    if isinstance(node, AgentNode):
        return node.context is None
    if isinstance(node, ConditionNode | DecisionNode):
        return True
    if isinstance(node, WaitNode):
        return isinstance(node.wait, QuestionWait)
    if isinstance(node, DeterministicNode) and scope is not None:
        return node.operation == "youtrack_issue_read" and node.grant_id == scope.grant_id
    return False


def issue_graph_operations(
    operations: set[str], grants: list[Grant], scope: YouTrackIssueScope | None,
) -> set[str]:
    controls = {"search_tools", "ask_user_question"}
    if scope is not None:
        return operations & (controls | {"youtrack_issue_read"})
    providers = {grant.kind for grant in grants} - {"youtrack"}
    return (operations & controls) | {
        operation for operation in operations
        if (descriptor := descriptor_for(operation)) is not None
        and descriptor.provider in providers and descriptor.effect == "read"
    }


def supports_youtrack_issue_scope(kind: str, read_only: bool, policy: ConnectionPolicy) -> bool:
    product = policy.product or {}
    return (kind == "youtrack" and read_only and product.get("provider") == "youtrack"
            and product.get("account_scope") == "full"
            and policy.allows("youtrack_issue_read"))


def check_issue_grant(scope: YouTrackIssueScope, grant: Grant) -> None:
    if (grant.id != scope.grant_id
            or not supports_youtrack_issue_scope(grant.kind, grant.read_only, ConnectionPolicy.model_validate(grant.policy))):
        raise PermissionError("Select one read-only, account-wide YouTrack product grant for this issue.")


def check_issue_dispatch(scope: YouTrackIssueScope, grant: Grant, operation: str, args: dict[str, Any]) -> None:
    check_issue_grant(scope, grant)
    if (operation != "youtrack_issue_read" or args.get("issue_id") != scope.issue_id
            or args.get("link_depth", 0) != 0):
        raise PermissionError("This run permits only the selected YouTrack issue without linked issues.")
