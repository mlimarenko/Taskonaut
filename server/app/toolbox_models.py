"""Toolbox publications. Saved secrets never enter editor responses."""

import re
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from .toolbox_catalog import profiles, validate_options
from .toolbox_profiles import Field as SourceField
from .toolbox_profiles import Group

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")]
Secret = Annotated[SecretStr, Field(min_length=1, max_length=8192)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RemoteSettings(Contract):
    kind: Literal["remote"] = "remote"
    base_url: str = Field(max_length=2048)
    toolset: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")

    @field_validator("base_url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.port == 0 or url.username is not None
                or url.query or url.fragment or not re.fullmatch(r"https://[A-Za-z0-9_.:\[\]-]+(?:/[\w-]+)*/?", value)
                or url.path.rstrip("/").endswith("/mcp")):
            raise ValueError("Use the HTTPS base URL before /mcp.")
        return value.rstrip("/")


class RemoteSource(RemoteSettings):
    token: Secret


class RemoteInput(RemoteSettings):
    token: Secret | None = None


class PostgresSettings(Contract):
    kind: Literal["postgres"] = "postgres"
    host: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,62}$")
    username: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}$")
    sslmode: Literal["require", "verify-full", "disable"] = "verify-full"


class PostgresSource(PostgresSettings):
    password: Secret


class PostgresInput(PostgresSettings):
    password: Secret | None = None


class ManagedSettings(Contract):
    kind: Literal["managed"] = "managed"
    engine: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")
    options: dict[str, str] = Field(max_length=32)

    @model_validator(mode="after")
    def profile(self) -> Self:
        self.options = validate_options(self.engine, self.options)
        return self


class ManagedSource(ManagedSettings):
    credential: Secret


class ManagedInput(ManagedSettings):
    credential: Secret | None = None


class ToolboxProfile(Contract):
    engine: str
    label: str
    group: Group
    fields: list[SourceField]
    google: bool
    sql: bool


type LocalSource = PostgresSource | ManagedSource
type Source = RemoteSource | LocalSource
type SourceInput = RemoteInput | PostgresInput | ManagedInput


class Relation(Contract):
    schema_name: Identifier
    table: Identifier
    columns: list[Identifier] = Field(min_length=1, max_length=1600)


class QueryParameter(Contract):
    name: Name
    column: Identifier
    type: Literal["string", "integer", "boolean", "float"]


class Query(Relation):
    name: Name
    description: str = Field(min_length=1, max_length=512)
    columns: list[Identifier] = Field(min_length=1, max_length=32)
    parameters: list[QueryParameter] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if (not self.description.strip() or len(set(self.columns)) != len(self.columns)
                or len({p.name for p in self.parameters}) != len(self.parameters)
                or len({p.column for p in self.parameters}) != len(self.parameters)):
            raise ValueError("Provide a description, unique columns and unique parameters.")
        return self


class RemoteTool(Contract):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    name: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")
    description: str = Field(max_length=4096)
    input_schema: dict[str, Any]
    read_only: bool = True


class ToolboxSettings(Contract):
    source: Annotated[RemoteSettings | PostgresSettings | ManagedSettings, Field(discriminator="kind")] | None
    tools: list[RemoteTool]
    queries: list[Query]


class ToolboxCatalog(Contract):
    tools: list[RemoteTool]
    relations: list[Relation]


class ToolboxDiscover(Contract):
    source: Annotated[SourceInput, Field(discriminator="kind")]


class ToolboxPublish(ToolboxDiscover):
    tools: list[RemoteTool] = Field(default_factory=list, max_length=100)
    queries: list[Query] = Field(default_factory=list, max_length=32)
    generation: int = Field(ge=0)

    @property
    def read_only(self) -> bool:
        return all(t.read_only for t in self.tools)

    @model_validator(mode="after")
    def selection(self) -> Self:
        names = [item.name for item in (*self.tools, *self.queries)]
        sql = isinstance(self.source, PostgresInput) or (
            isinstance(self.source, ManagedInput) and profiles()[self.source.engine].sql is not None
        )
        if (not names or len(set(names)) != len(names)
                or (not sql and self.queries)
                or (sql and any(t.name != "execute_sql" or t.read_only for t in self.tools))):
            raise ValueError("Select distinct tools for exactly one source.")
        return self


class ToolboxTest(Contract):
    source: Annotated[PostgresInput | ManagedInput, Field(discriminator="kind")]
    query: Query | Name
    arguments: dict[str, Any]

    @model_validator(mode="after")
    def preview_selection(self) -> Self:
        if self.query == "execute_sql":
            raise ValueError("Preview a saved query, not an SQL command.")
        return self


class ToolboxPreview(Contract):
    rows: list[dict[str, Any]] = Field(max_length=100)
