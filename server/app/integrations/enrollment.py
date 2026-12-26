"""Enrollment and grant rules for project and account integrations."""

from collections.abc import Callable
from typing import Any

from pydantic import Field

from ..connector_errors import ConnectorError
from ..project_connections import AccountTokenConnection, TokenConnection, carried_write_consent
from .accounts import (
    GitLabConnection,
    ProjectConnection,
    SonarQubeConnection,
    gitlab_connection,
    project_connection,
    sonarqube_connection,
)
from .ironrag import IronRAGConnection, ironrag_connection


class AccountWriteConnection(AccountTokenConnection):
    """Account-wide scope with an explicit boolean write consent (YouTrack, SonarQube).

    Absence of ``write`` matches ``AccountTokenConnection`` (read-only); Taskonaut
    never infers write consent from a broad token or a later policy change.
    """

    write: bool = Field(strict=True, description="Explicit consent for guarded write actions.")


class YouTrackTokenConnection(TokenConnection):
    base_url: str = Field(max_length=2048)
    project_ids: list[str] = Field(min_length=1, max_length=100)


class IronRAGTokenConnection(TokenConnection):
    base_url: str = Field(max_length=2048)
    library_refs: list[str] = Field(min_length=1, max_length=20)


def grant_config(
    provider: str, credentials: dict[str, Any],
) -> tuple[GitLabConnection | SonarQubeConnection | ProjectConnection | None,
           ProjectConnection | None, IronRAGConnection | None, list[int | str | None]]:
    if provider == "gitlab":
        return gitlab_connection(credentials), None, None, [None]
    if provider == "sonarqube":
        return sonarqube_connection(credentials), None, None, [None]
    if provider == "youtrack":
        project = project_connection(provider, credentials)
        if project.all_projects:
            return project, None, None, [None]
        return None, project, None, list(project.project_ids)
    if provider == "ironrag":
        library = ironrag_connection(credentials)
        return None, None, library, list(library.library_refs)
    raise ValueError(f"Unsupported integration provider: {provider}")


def projection(provider: str, read_only: bool) -> str | None:
    return "gitlab-organization-read-only" if provider == "gitlab" and not read_only else None


def token_wide(provider: str, account_config: object) -> bool:
    return provider == "ironrag" and account_config is not None


def account_read_only(provider: str, account_config: object) -> bool:
    return provider == "youtrack" and isinstance(account_config, ProjectConnection) and not account_config.write


def claim_policy(
    provider: str, identity: str, claim_grant: Callable[[], str | None], read_only: bool,
    account_config: object, project_config: object,
) -> dict[str, bool]:
    config = project_config or account_config
    if (provider == "youtrack" and identity == claim_grant() and not read_only
            and isinstance(config, ProjectConnection) and config.write):
        return {"claim": True, "write": True}
    return {}


def _narrow_gitlab(value: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    account = gitlab_connection(value)
    if (account.base_url != reference.get("base_url") or reference.get("account_scope") != "full"
            or "project_id" in reference):
        raise PermissionError("The selected GitLab account changed. Reconnect with account-wide consent.")
    return {**value, "base_url": account.base_url, "account_scope": "full"}


def _narrow_sonarqube(value: dict[str, Any], reference: dict[str, Any], read_only: bool) -> dict[str, Any]:
    account = sonarqube_connection(value)
    if account.base_url != reference.get("base_url") or reference.get("account_scope") != "full":
        raise PermissionError("The selected account changed. Select the connection again.")
    if not read_only and not account.write:
        raise PermissionError("The SonarQube write consent changed. Reconnect the account.")
    return {**value, "base_url": account.base_url, "account_scope": "full", "write": account.write}


def _narrow_youtrack(value: dict[str, Any], reference: dict[str, Any], read_only: bool) -> dict[str, Any]:
    config = project_connection("youtrack", value)
    if config.base_url != reference.get("base_url"):
        raise PermissionError("The selected project connection changed.")
    if config.all_projects:
        if (reference.get("account_scope") != "full" or "project_id" in reference
                or (not read_only and not config.write)):
            raise PermissionError("The selected YouTrack account scope changed.")
        return {**value, "base_url": config.base_url, "account_scope": "full",
                **({"write": True} if config.write else {})}
    if reference.get("project_id") in config.project_ids:
        return {**value, "base_url": config.base_url, "project_ids": [reference["project_id"]]}
    raise PermissionError("The selected project connection changed.")


def _narrow_ironrag(value: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    config = ironrag_connection(value)
    if config.base_url != reference["base_url"]:
        raise PermissionError("The selected library connection changed.")
    if reference.get("account_scope") != "full":
        selected = config.narrowed([reference["library_ref"]])
        return {**value, "base_url": selected.base_url, "library_refs": list(selected.library_refs)}
    return value


def narrow(provider: str, value: dict[str, Any], reference: dict[str, Any], read_only: bool) -> dict[str, Any]:
    if provider == "gitlab":
        return _narrow_gitlab(value, reference)
    if provider == "sonarqube":
        return _narrow_sonarqube(value, reference, read_only)
    if provider == "youtrack":
        return _narrow_youtrack(value, reference, read_only)
    if provider == "ironrag":
        return _narrow_ironrag(value, reference)
    raise ValueError(f"Unsupported integration provider: {provider}")


def _connect_ironrag(body: IronRAGTokenConnection) -> tuple[dict[str, Any], bool | None]:
    library = ironrag_connection({
        "base_url": body.base_url, "library_refs": body.library_refs, "api_key": body.token.get_secret_value(),
    })
    return {"base_url": library.base_url, "library_refs": list(library.library_refs),
            "api_key": library.api_key, "kind": "personal"}, None


def _connect_youtrack(body: YouTrackTokenConnection) -> tuple[dict[str, Any], bool | None]:
    project = project_connection("youtrack", {
        "base_url": body.base_url, "project_ids": body.project_ids, "token": body.token.get_secret_value(),
    })
    return {"base_url": project.base_url, "project_ids": list(project.project_ids),
            "token": project.token, "kind": "personal"}, None


def _connect_account(
    provider: str, body: AccountTokenConnection,
) -> tuple[dict[str, Any], bool | None] | None:
    raw: dict[str, Any] = {
        "base_url": body.base_url, "account_scope": body.account_scope, "token": body.token.get_secret_value(),
    }
    if provider == "gitlab" and type(body) is AccountTokenConnection:
        account = gitlab_connection(raw)
        return {**raw, "base_url": account.base_url, "kind": "personal"}, None
    if provider == "sonarqube" and type(body) is AccountWriteConnection:
        raw["write"] = body.write
        sonar = sonarqube_connection(raw)
        return {**raw, "base_url": sonar.base_url, "kind": "personal"}, not sonar.write
    if provider == "youtrack" and type(body) in (AccountTokenConnection, AccountWriteConnection):
        if isinstance(body, AccountWriteConnection) and body.write:
            raw["write"] = True
        tracker = project_connection(provider, raw)
        return {**raw, "base_url": tracker.base_url, "kind": "personal"}, not tracker.write
    return None


def connect(provider: str, body: object) -> tuple[dict[str, Any], bool | None]:
    """Validate the exact enrollment form before reading its secret."""
    if provider == "ironrag" and type(body) is IronRAGTokenConnection:
        return _connect_ironrag(body)
    if provider == "youtrack" and type(body) is YouTrackTokenConnection:
        return _connect_youtrack(body)
    if isinstance(body, AccountTokenConnection):
        connected = _connect_account(provider, body)
        if connected is not None:
            return connected
    raise ConnectorError(f"Use the explicit {provider} connection form.", dispatched=False)


def _edit_ironrag(
    current: dict[str, Any], base: Any, secret: Any, library_refs: list[str] | None,
) -> tuple[dict[str, Any], bool | None]:
    config = ironrag_connection({"base_url": base, "api_key": secret,
                                 "library_refs": library_refs if library_refs is not None else current.get("library_refs")})
    return {"base_url": config.base_url, "library_refs": list(config.library_refs),
            "api_key": config.api_key, "kind": "personal"}, None


def _edit_youtrack(
    current: dict[str, Any], base: Any, secret: Any, project_ids: list[str] | None,
    account_scope: str | None, write: bool | None,
) -> tuple[dict[str, Any], bool | None]:
    scope = None if project_ids is not None else account_scope or (
        "full" if current.get("account_scope") == "full" else None)
    projects = project_ids if project_ids is not None else current.get("project_ids")
    consent = carried_write_consent(
        current.get("write"),
        {"base_url": current.get("base_url"), "account_scope": current.get("account_scope"),
         "project_ids": list(current.get("project_ids") or [])},
        {"base_url": base, "account_scope": scope, "project_ids": [] if scope == "full" else list(projects or [])},
        write,
    )
    raw = {"base_url": base, "token": secret, "kind": "personal", "write": consent,
           **({"account_scope": "full"} if scope == "full" else {"project_ids": projects})}
    config = project_connection("youtrack", raw)
    return ({"base_url": config.base_url, "token": config.token, "kind": "personal",
             **({"account_scope": "full", "write": config.write} if scope == "full" else
                {"project_ids": list(config.project_ids), **({"write": True} if config.write else {})})},
            not config.write)


def _edit_sonarqube(
    current: dict[str, Any], base: Any, secret: Any, write: bool | None,
) -> tuple[dict[str, Any], bool | None]:
    raw = {"base_url": base, "account_scope": "full", "kind": "personal", "token": secret}
    raw["write"] = write if write is not None else current.get("write") is True
    config = sonarqube_connection(raw)
    return {"base_url": config.base_url, "account_scope": "full", "token": config.token,
            "kind": "personal", "write": config.write}, not config.write


def _edit_gitlab(base: Any, secret: Any) -> tuple[dict[str, Any], bool | None]:
    raw = {"base_url": base, "account_scope": "full", "kind": "personal", "token": secret}
    config = gitlab_connection(raw)
    return {"base_url": config.base_url, "account_scope": "full", "token": config.token, "kind": "personal"}, None


def edit(provider: str, current: dict[str, Any], *, token: str | None, base_url: str | None,
         project_ids: list[str] | None, library_refs: list[str] | None, account_scope: str | None,
         write: bool | None) -> tuple[dict[str, Any], bool | None]:
    base = current.get("base_url") if base_url is None else base_url
    secret = token if token is not None else current.get("api_key" if provider == "ironrag" else "token")
    if provider == "ironrag":
        return _edit_ironrag(current, base, secret, library_refs)
    if provider == "youtrack":
        return _edit_youtrack(current, base, secret, project_ids, account_scope, write)
    if provider == "sonarqube":
        return _edit_sonarqube(current, base, secret, write)
    if provider == "gitlab":
        return _edit_gitlab(base, secret)
    raise ValueError(f"Unsupported integration provider: {provider}")
