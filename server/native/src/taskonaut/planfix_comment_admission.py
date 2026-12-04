"""Bind a Planfix comment to a saved project read and one publication intent."""

from typing import Any

from app.planfix import COMMENT_OPERATION

from .agent_graph_contracts import AgentGraphDefinition, DeterministicNode, LiteralBinding, ReferenceBinding
from .contracts import Grant
from .target_claims import inputs_digest


def planfix_comment_source(definition: AgentGraphDefinition, node: DeterministicNode) -> DeterministicNode:
    if node.operation != COMMENT_OPERATION or set(node.inputs) != {"task_id", "intent", "description"}:
        raise ValueError("A Planfix comment requires a task read, a saved intent and a description.")
    task, intent, description = (node.inputs[name] for name in ("task_id", "intent", "description"))
    if (
        not isinstance(task, ReferenceBinding) or task.field != "task_id"
        or not isinstance(intent, LiteralBinding) or not isinstance(intent.value, str)
        or not isinstance(description, (ReferenceBinding, LiteralBinding))
    ):
        raise ValueError("Bind the Planfix task to a saved read and use a literal publication intent.")
    try:
        reader = definition.node(task.node_id)
    except StopIteration:
        raise ValueError("The Planfix comment has no saved task read.") from None
    if (
        not isinstance(reader, DeterministicNode) or reader.operation != "planfix_task_read"
        or task.field not in reader.outputs or reader.grant_id == node.grant_id
    ):
        raise ValueError("Read the Planfix task on a separate connection before adding a comment.")
    return reader


def planfix_comment_target(writer: Grant, reader: Grant, arguments: dict[str, Any]) -> str:
    write = writer.policy.get("product") or {}
    read = reader.policy.get("product") or {}
    account, project = write.get("base_url"), write.get("project_id")
    if (
        writer.kind != "planfix" or writer.read_only or write.get("write") is not True
        or reader.kind != "planfix" or not reader.read_only or read.get("write") is not False
        or writer.id == reader.id or not isinstance(account, str) or not account
        or type(project) is not int or project < 1 or type(read.get("project_id")) is not int
        or read.get("base_url") != account or read.get("project_id") != project
    ):
        raise PermissionError("Use separate Planfix read and comment grants for the same account and project.")
    # A new visit, edited text, or a replaced token cannot unlock the same intent.
    digest = inputs_digest(COMMENT_OPERATION, {
        "account": account, "project_id": project,
        "task_id": arguments["task_id"], "intent": arguments["intent"],
    })
    return f"grant:planfix-comment:{digest}"
