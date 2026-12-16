"""Shared wire contract for explicitly selected, token-scoped MCP tools."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from .connector_errors import ConnectorError
from .connector_schemas import Args

MCP_OPERATIONS = {"piping": "piping_mcp", "ironrag": "ironrag_mcp", "toolbox": "toolbox_mcp"}
TOOLBOX_EXECUTE = "toolbox_execute_mcp"
MCP_NAMES = frozenset((*MCP_OPERATIONS.values(), TOOLBOX_EXECUTE))
MAX_CATALOG_TOOLS = 2048
MAX_TOOL_NAME_LENGTH = 256
MAX_CATALOG_PAGES = 100
MAX_CURSOR_LENGTH = 4096


def toolbox_operation(read_only: bool) -> str:
    # Read publications retain their original graph capability and authority digest.
    return MCP_OPERATIONS["toolbox"] if read_only else TOOLBOX_EXECUTE


def mcp_operation(provider: str, *, read_only: bool) -> str | None:
    return toolbox_operation(read_only) if provider == "toolbox" else MCP_OPERATIONS.get(provider)


class MCPToolArgs(Args):
    method: Literal["tools/list", "tools/call"]
    cursor: str | None = Field(default=None, max_length=MAX_CURSOR_LENGTH)
    name: str | None = Field(default=None, max_length=MAX_TOOL_NAME_LENGTH)
    arguments: dict[str, Any] | None = Field(default=None)

    @model_validator(mode="after")
    def validate_method(self) -> Self:
        if not self.cursor:
            self.cursor = None
        if not self.name:
            self.name = None
        if self.method == "tools/call" and self.name is None:
            raise ValueError("tools/call requires the exact MCP tool name.")
        return self

    @model_serializer(mode="wrap")
    def canonical(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The flat SDK handler omits optional nulls before dispatch.
        return {key: value for key, value in handler(self).items() if value is not None}


def is_catalog_request(arguments: Mapping[str, object]) -> bool:
    return arguments.get("method") == "tools/list"


async def catalog_names(
    page: Callable[[str | None], Awaitable[tuple[list[str], str | None]]],
) -> list[str]:
    """Keep the server's order, never return a partial snapshot."""
    names: dict[str, None] = {}
    seen: set[str] = set()
    cursor = None
    for _ in range(MAX_CATALOG_PAGES):
        batch, cursor = await page(cursor)
        names.update(dict.fromkeys(batch))
        if len(names) > MAX_CATALOG_TOOLS:
            raise ConnectorError("MCP tool catalog exceeds the name limit.", code="invalid_response", dispatched=True)
        if cursor is None:
            return list(names)
        if cursor in seen:
            raise ConnectorError("MCP tool catalog repeated a cursor.", code="invalid_response", dispatched=True)
        seen.add(cursor)
    raise ConnectorError("MCP tool catalog exceeds the page limit.", code="invalid_response", dispatched=True)
