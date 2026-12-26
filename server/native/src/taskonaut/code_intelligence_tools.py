"""Read-only workspace code intelligence tools dispatched to the isolated guest helper."""

import json
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_ai import RunContext
from pydantic_ai.capabilities import Capability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.tools import Tool

from .contracts import RunScope
from .database import Database

CODE_INTELLIGENCE_TOOLS = (
    "code_outline",
    "code_find_references",
    "code_diagnostics",
    "code_impact",
)
HELPER_PATH = "/opt/taskonaut/helpers/code_intelligence.py"
MAX_RESULT_BYTES = 64 * 1024
DISPATCH_TIMEOUT_SECONDS = 25
MAX_PATH_LENGTH = 512
MAX_SYMBOL_LENGTH = 200
MAX_RESULTS_LIMIT = 200
DEFAULT_MAX_RESULTS = 50
_EXPECTED_RESPONSE_KEYS = frozenset({"tool", "provider", "truncated", "items", "diagnostics", "impact"})


def _validate_relative_path(value: str, *, allow_empty: bool) -> str:
    if "\x00" in value or "\\" in value:
        raise ValueError("Path contains disallowed characters.")
    if len(value) > MAX_PATH_LENGTH:
        raise ValueError("Path exceeds the 512-character limit.")
    if value == "":
        if allow_empty:
            return ""
        raise ValueError("A workspace-relative path is required.")
    if value.startswith("/"):
        raise ValueError("Path must be relative to the workspace root.")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or ".." in parsed.parts:
        raise ValueError("Path traversal outside the workspace is not allowed.")
    normalized = parsed.as_posix()
    if normalized == ".":
        return "" if allow_empty else (_raise_required_path())
    return normalized


def _raise_required_path() -> str:
    raise ValueError("A workspace-relative file path is required.")


def _validate_symbol(value: str, *, allow_empty: bool) -> str:
    if "\x00" in value:
        raise ValueError("Symbol contains disallowed characters.")
    stripped = value.strip()
    if len(stripped) > MAX_SYMBOL_LENGTH:
        raise ValueError("Symbol exceeds the 200-character limit.")
    if not stripped and not allow_empty:
        raise ValueError("A non-empty symbol is required.")
    return stripped


class CodeOutlineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=MAX_PATH_LENGTH)
    max_results: int = Field(default=DEFAULT_MAX_RESULTS, ge=1, le=MAX_RESULTS_LIMIT)

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        return _validate_relative_path(value, allow_empty=False)


class CodeFindReferencesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=1, max_length=MAX_SYMBOL_LENGTH)
    path: str = Field(default="", max_length=MAX_PATH_LENGTH)
    max_results: int = Field(default=DEFAULT_MAX_RESULTS, ge=1, le=MAX_RESULTS_LIMIT)

    @field_validator("symbol")
    @classmethod
    def check_symbol(cls, value: str) -> str:
        return _validate_symbol(value, allow_empty=False)

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        return _validate_relative_path(value, allow_empty=True)


class CodeDiagnosticsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=MAX_PATH_LENGTH)
    max_results: int = Field(default=DEFAULT_MAX_RESULTS, ge=1, le=MAX_RESULTS_LIMIT)

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        return _validate_relative_path(value, allow_empty=False)


class CodeImpactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(default="", max_length=MAX_SYMBOL_LENGTH)
    path: str = Field(default="", max_length=MAX_PATH_LENGTH)
    max_results: int = Field(default=DEFAULT_MAX_RESULTS, ge=1, le=MAX_RESULTS_LIMIT)

    @field_validator("symbol")
    @classmethod
    def check_symbol(cls, value: str) -> str:
        return _validate_symbol(value, allow_empty=True)

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        return _validate_relative_path(value, allow_empty=True)

    @model_validator(mode="after")
    def require_target(self) -> CodeImpactInput:
        if not self.symbol and not self.path:
            raise ValueError("Provide a symbol or a workspace-relative path.")
        return self


def _grant_is_browser_only(grant: Any) -> bool:
    policy = getattr(grant, "policy", None)
    if isinstance(policy, dict):
        return bool(policy.get("browser_only", False))
    return bool(getattr(policy, "browser_only", False))


async def _authorize_code_intelligence(database: Database, scope: RunScope) -> None:
    grants = await database.authorize_scope(scope)
    if any(_grant_is_browser_only(grant) for grant in (*grants, *scope.grants)):
        raise ToolFailed("Browser-only policy prohibits workspace code intelligence.")


async def _dispatch_code_intelligence(
    database: Database,
    ctx: RunContext[RunScope],
    tool_name: str,
    model: BaseModel,
) -> dict[str, Any]:
    await _authorize_code_intelligence(database, ctx.deps)
    payload = {"tool": tool_name, **model.model_dump(mode="json")}
    request_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    result = await ctx.workspace.run(
        ["python3", "-I", HELPER_PATH, "--request", request_json],
        timeout=DISPATCH_TIMEOUT_SECONDS,
    )
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout or "").strip()[:240]
        if detail:
            try:
                parsed_err = json.loads(detail)
                if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), str):
                    detail = parsed_err["error"][:200]
            except ValueError:
                pass
        raise ToolFailed(
            f"Code intelligence failed: {detail}" if detail else "Code intelligence failed in the workspace."
        )
    stdout = result.stdout or ""
    if len(stdout.encode("utf-8")) > MAX_RESULT_BYTES:
        raise ToolFailed("Code intelligence output exceeded the 64 KiB limit.")
    try:
        parsed = json.loads(stdout)
    except ValueError as error:
        raise ToolFailed("Code intelligence returned invalid JSON.") from error
    if not isinstance(parsed, dict) or not _EXPECTED_RESPONSE_KEYS.issubset(parsed.keys()):
        raise ToolFailed("Code intelligence returned an unexpected response shape.")
    return parsed


def code_intelligence_capability(database: Database) -> Capability[RunScope]:
    """Build the static read-only code intelligence capability for native workspaces."""

    async def code_outline(
        ctx: RunContext[RunScope], path: str, max_results: int = DEFAULT_MAX_RESULTS,
    ) -> dict[str, Any]:
        """Return classes, functions, methods, signatures, decorators, and line spans for one file.

        Args:
            path: Workspace-relative POSIX file path.
            max_results: Maximum number of outline entries (1..200).
        """
        try:
            validated = CodeOutlineInput(path=path, max_results=max_results)
        except ValidationError as error:
            raise ToolFailed(str(error.errors()[0]["msg"])) from error
        return await _dispatch_code_intelligence(database, ctx, "code_outline", validated)

    async def code_find_references(
        ctx: RunContext[RunScope],
        symbol: str,
        path: str = "",
        max_results: int = DEFAULT_MAX_RESULTS,
    ) -> dict[str, Any]:
        """Find word-bounded or AST-aware references to a symbol inside the workspace.

        Args:
            symbol: Identifier or dotted symbol name to locate.
            path: Optional workspace-relative directory or file scope.
            max_results: Maximum number of references (1..200).
        """
        try:
            validated = CodeFindReferencesInput(symbol=symbol, path=path, max_results=max_results)
        except ValidationError as error:
            raise ToolFailed(str(error.errors()[0]["msg"])) from error
        return await _dispatch_code_intelligence(database, ctx, "code_find_references", validated)

    async def code_diagnostics(
        ctx: RunContext[RunScope], path: str, max_results: int = DEFAULT_MAX_RESULTS,
    ) -> dict[str, Any]:
        """Return read-only syntax and optional static diagnostics for one file without writing caches.

        Args:
            path: Workspace-relative POSIX file path.
            max_results: Maximum number of diagnostics (1..200).
        """
        try:
            validated = CodeDiagnosticsInput(path=path, max_results=max_results)
        except ValidationError as error:
            raise ToolFailed(str(error.errors()[0]["msg"])) from error
        return await _dispatch_code_intelligence(database, ctx, "code_diagnostics", validated)

    async def code_impact(
        ctx: RunContext[RunScope],
        symbol: str = "",
        path: str = "",
        max_results: int = DEFAULT_MAX_RESULTS,
    ) -> dict[str, Any]:
        """Summarize direct files, importers, and matching test files impacted by a symbol or file.

        Args:
            symbol: Optional identifier or dotted symbol name.
            path: Optional workspace-relative file path.
            max_results: Maximum files per impact bucket (1..200).
        """
        try:
            validated = CodeImpactInput(symbol=symbol, path=path, max_results=max_results)
        except ValidationError as error:
            raise ToolFailed(str(error.errors()[0]["msg"])) from error
        return await _dispatch_code_intelligence(database, ctx, "code_impact", validated)

    return Capability(
        id="taskonaut_code_intelligence",
        tools=[
            Tool(code_outline),
            Tool(code_find_references),
            Tool(code_diagnostics),
            Tool(code_impact),
        ],
    )
