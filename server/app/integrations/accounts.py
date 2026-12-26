"""Installation-owned endpoints and project boundaries for connected services."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from ..connector_errors import ConnectorError
from ..project_connections import installation_endpoint

GITLAB_ENDPOINT_INVALID = "The GitLab endpoint is invalid."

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

    @property
    def endpoint_identity(self) -> tuple[str, int, str]:
        """One physical dispatch fence across all grants for this installation."""
        url = urlsplit(self.base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment):
            raise ValueError(GITLAB_ENDPOINT_INVALID)
        try:
            host = url.hostname.rstrip(".").encode("idna").decode("ascii").lower()
            port = url.port
        except (UnicodeError, ValueError):
            raise ValueError(GITLAB_ENDPOINT_INVALID) from None
        path = unquote(url.path).rstrip("/")
        if not host or "%" in path or "\\" in path or any(part in {".", ".."} for part in path.split("/")):
            raise ValueError(GITLAB_ENDPOINT_INVALID)
        return host, port or 443, path


def gitlab_connection(credentials: Mapping[str, object]) -> GitLabConnection:
    if credentials.get("account_scope") != "full" or "project_ids" in credentials:
        raise ConnectorError("Reconnect GitLab with explicit account-wide consent; legacy project scopes cannot be expanded.", dispatched=False)
    base_url, token = installation_endpoint(credentials, api_suffix="/api/v4")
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
    base_url, token = installation_endpoint(credentials)
    return SonarQubeConnection(base_url, token, write=write)


def project_connection(provider: str, credentials: Mapping[str, object]) -> ProjectConnection:
    """Validate the YouTrack project boundary without widening it."""
    if provider != "youtrack":
        raise ConnectorError("Unsupported project connection provider.", dispatched=False)
    canonical, token = installation_endpoint(credentials)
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
