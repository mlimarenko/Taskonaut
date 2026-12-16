"""Server-owned Toolbox configuration. Clients select a profile, never a tool implementation."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

Options = dict[str, str]
Config = dict[str, Any]
Group = Literal["sql", "analytics", "distributed", "documents", "graph", "cache", "search", "cloud"]


@dataclass(frozen=True)
class Field:
    key: str
    default: str = ""
    choices: tuple[str, ...] = ()
    required: bool = True


@dataclass(frozen=True)
class Read:
    name: str
    description: str
    tool: Callable[[Options], Config]
    arguments: Callable[[Options], Config] = lambda _: {}


@dataclass(frozen=True)
class SQL:
    tool: str
    metadata: str
    quote: str
    placeholder: Callable[[int, str, str], str]
    limit: Literal["limit", "top", "fetch"] = "limit"
    qualified: bool = True
    metadata_option: str | None = None


@dataclass(frozen=True)
class Profile:
    label: str
    group: Group
    fields: tuple[Field, ...]
    configure: Callable[[Options, str], Config]
    sql: SQL | None = None
    reads: tuple[Read, ...] = ()
    probe: Read | None = None
    google: bool = False
    sql_executor: str | None = None

    @property
    def execute_tool(self) -> str | None:
        if self.sql_executor or not self.sql:
            return self.sql_executor
        return self.sql.tool.removesuffix("-sql") + "-execute-sql"
