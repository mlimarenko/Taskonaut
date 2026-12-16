"""Connection policy shared by discovery, approval and dispatch."""

from typing import TYPE_CHECKING, Literal, assert_never

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from pydantic_ai.tools import ToolDefinition

if TYPE_CHECKING:
    from app.capabilities import CapabilityDescriptor

PROHIBITED_TOOLS = frozenset({
    "merge_pull_request", "delete_repository", "delete_file",
    "pull_request_review_write", "create_and_submit_pull_request_review",
})
ApprovalRequirement = Literal["always", "never", "connection"]


def read_only_tool(tool: ToolDefinition) -> bool:
    from app.capabilities import descriptor_for

    binding = (tool.metadata or {}).get("taskonaut_connection")
    if isinstance(binding, dict) and "operation" in binding:
        desc = descriptor_for(binding["operation"])
        if desc is not None:
            return desc.effect == "read"
    annotations = (tool.metadata or {}).get("annotations")
    if not isinstance(annotations, dict):
        return False
    return annotations.get("readOnlyHint") is True


def approval_requirement(tool: ToolDefinition) -> ApprovalRequirement:
    if tool.kind == "unapproved":
        return "always"
    from app.capabilities import descriptor_for

    binding = (tool.metadata or {}).get("taskonaut_connection")
    if isinstance(binding, dict) and "operation" in binding:
        desc = descriptor_for(binding["operation"])
        if desc is not None:
            return desc.approval
    if read_only_tool(tool):
        return "never"
    return "connection"


class ConnectionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_tools: list[str] | None = Field(default=None, max_length=200)
    excluded_tools: list[str] = Field(default_factory=list, max_length=200)
    allowed_effects: list[str] | None = Field(default=None, max_length=10)
    browser_only: bool = False
    require_approval: bool = True
    product: dict[str, JsonValue] | None = None

    @field_validator("excluded_tools")
    @classmethod
    def validate_excluded_tools(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Excluded operations must be unique.")
        if any(not name or len(name) > 150 for name in value):
            raise ValueError("Excluded operations must be bounded operation names.")
        return value

    def allows(self, operation: str) -> bool:
        if self.browser_only:
            return False
        if operation in PROHIBITED_TOOLS:
            return False
        # One ordered decision: an explicit exclusion always wins over any allow.
        if operation in self.excluded_tools:
            return False
        if operation == "slack_search" and self.product is not None and self.product.get("access") == "bot":
            return False
        from app.capabilities import descriptor_for
        from app.mcp_tools import MCP_OPERATIONS
        from app.youtrack_tools import ACCOUNT_WRITE_OPERATIONS, PROJECT_WRITE_OPERATIONS, WORK_OPERATIONS

        product = self.product or {}
        if operation == MCP_OPERATIONS["ironrag"] and product.get("account_scope") != "full":
            return False
        if operation in PROJECT_WRITE_OPERATIONS:
            shared = product.get("account_scope") == "full" and "project_id" not in product
            if (shared or operation in WORK_OPERATIONS) and product.get("claim") is not True:
                return False
            if product.get("write") is not True or (
                not shared and (not product.get("project_id") or product.get("account_scope"))
            ):
                return False
        elif operation == "youtrack_issue_comment":
            if product.get("account_scope") == "full":
                pass  # The existing account-wide consent is unchanged.
            elif (product.get("write") is True and product.get("project_id")
                  and not product.get("account_scope")):
                pass  # The host binds this comment to the confirmed tracker issue.
            else:
                return False
        elif operation in ACCOUNT_WRITE_OPERATIONS and product.get("account_scope") != "full":
            return False
        desc = descriptor_for(operation)
        if desc is not None:
            if desc.risk == "critical":
                return False
            if self.allowed_effects is not None and desc.effect not in self.allowed_effects:
                return False
        if self.allowed_tools is None:
            return True
        return operation in self.allowed_tools

    def needs_approval(self, requirement: ApprovalRequirement) -> bool:
        match requirement:
            case "always":
                return True
            case "never":
                return False
            case "connection":
                return self.require_approval
            case _:
                assert_never(requirement)

    def permits_connector(self, descriptor: "CapabilityDescriptor", *, kind: str, read_only: bool) -> bool:
        from app.mcp_tools import toolbox_operation

        if kind == "toolbox" and descriptor.operation != toolbox_operation(read_only):
            return False
        return (descriptor.provider == kind and (not read_only or descriptor.effect == "read")
                and self.allows(descriptor.operation))
