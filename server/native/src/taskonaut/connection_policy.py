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
        from app.integrations.catalog import grant_allows

        if not grant_allows(operation, self.product or {}):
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

    def permits_connector(self, descriptor: CapabilityDescriptor, *, kind: str, read_only: bool) -> bool:
        from app.mcp_tools import toolbox_operation

        if kind == "toolbox" and descriptor.operation != toolbox_operation(read_only):
            return False
        return (descriptor.provider == kind and (not read_only or descriptor.effect == "read")
                and self.allows(descriptor.operation))
