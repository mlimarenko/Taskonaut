"""Installation-owned endpoints and project boundaries for connected services."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit, urlunsplit

from .connector_errors import ConnectorError


@dataclass(frozen=True)
class ProjectConnection:
    base_url: str
    project_ids: tuple[str, ...]
    token: str = field(repr=False)
    all_projects: bool = False
    # Explicit consent. A finite write grant must name exactly one project.
    write: bool = False


@dataclass(frozen=True)
class GitLabConnection:
    base_url: str
    token: str = field(repr=False)


def installation_endpoint(provider: str, credentials: Mapping[str, object]) -> tuple[str, str]:
    base_url = credentials.get("base_url")
    token = credentials.get("token")
    message = "Configure an explicit HTTPS installation endpoint and credential."
    if not isinstance(base_url, str) or base_url != base_url.strip():
        raise ConnectorError(message, dispatched=False)
    try:
        url = urlsplit(base_url)
        port = url.port
    except ValueError:
        raise ConnectorError(message, dispatched=False) from None
    path = url.path.rstrip("/")
    decoded = unquote(path)
    if (
        url.scheme != "https" or not url.hostname or url.username is not None
        or url.password is not None or url.query or url.fragment
        or port == 0 or "\\" in decoded or "%" in decoded
        or any(part in {".", ".."} for part in decoded.split("/"))
        or any(ord(char) <= 32 or ord(char) == 127 for char in base_url)
        or decoded.endswith("/api/v4" if provider == "gitlab" else "/api")
    ):
        raise ConnectorError(message, dispatched=False)
    if (
        not isinstance(token, str) or not token or token != token.strip()
        or any(ord(char) < 33 or ord(char) == 127 for char in token)
    ):
        raise ConnectorError(message, dispatched=False)
    return urlunsplit((url.scheme, url.netloc.lower(), path, "", "")), token


def gitlab_connection(credentials: Mapping[str, object]) -> GitLabConnection:
    if credentials.get("account_scope") != "full" or "project_ids" in credentials:
        raise ConnectorError("Reconnect GitLab with explicit account-wide consent; legacy project scopes cannot be expanded.", dispatched=False)
    base_url, token = installation_endpoint("gitlab", credentials)
    return GitLabConnection(base_url, token)


@dataclass(frozen=True)
class SonarQubeConnection:
    base_url: str
    token: str = field(repr=False)
    write: bool = False


def sonarqube_connection(credentials: Mapping[str, object]) -> SonarQubeConnection:
    """One installation endpoint with explicit account-wide consent.

    Every project the dedicated token may Browse is readable. A stored project
    list is rejected, so a narrower or wider scope is never reinterpreted
    silently; only the token's own Browse permissions bound the account.
    Administrative operations additionally require the enrollment's explicit
    ``write`` consent; an absent or malformed value stays read-only.
    """
    if (credentials.get("account_scope") != "full"
            or "project_key" in credentials or "project_keys" in credentials):
        raise ConnectorError(
            "Reconnect SonarQube with explicit account-wide consent; project lists are not accepted.",
            dispatched=False,
        )
    write = credentials.get("write", False)
    if write is not False and write is not True:
        raise ConnectorError("SonarQube write consent must be explicit.", dispatched=False)
    base_url, token = installation_endpoint("sonarqube", credentials)
    return SonarQubeConnection(base_url, token, write=write)


def carried_write_consent(current_write, current_binding, new_binding, requested_write):
    """A changed scope, project or endpoint does not inherit write consent."""
    if requested_write is not None:
        return requested_write is True
    if current_write is not True:
        return False
    return current_binding == new_binding


def project_connection(provider: str, credentials: Mapping[str, object]) -> ProjectConnection:
    """Validate the YouTrack project boundary without widening it."""
    if provider != "youtrack":
        raise ConnectorError("Unsupported project connection provider.", dispatched=False)
    canonical, token = installation_endpoint(provider, credentials)
    write = credentials.get("write")
    if write is not None and not isinstance(write, bool):
        raise ConnectorError("Reconnect YouTrack with an explicit write consent.", dispatched=False)
    if "account_scope" in credentials:
        if credentials["account_scope"] != "full" or "project_ids" in credentials:
            raise ConnectorError("Choose all readable projects or an exact list of project IDs, not both.", dispatched=False)
        return ProjectConnection(canonical, (), token, all_projects=True, write=write is True)
    projects = credentials.get("project_ids")
    if not isinstance(projects, list) or not 1 <= len(projects) <= 100:
        raise ConnectorError("Configure allowed project IDs.", dispatched=False)
    pattern = r"[0-9]+-[0-9]+"
    if any(not isinstance(item, str) or re.fullmatch(pattern, item) is None for item in projects):
        raise ConnectorError("Select canonical project IDs for this connection.", dispatched=False)
    if len(set(projects)) != len(projects):
        raise ConnectorError("Select each allowed project only once.", dispatched=False)
    if write is True and len(projects) != 1:
        raise ConnectorError(
            "YouTrack write consent requires exactly one explicit project ID.", dispatched=False,
        )
    return ProjectConnection(canonical, tuple(sorted(projects)), token, write=write is True)
