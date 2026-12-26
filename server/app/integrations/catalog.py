"""Static registrations for engineering services. No user-supplied imports."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import ModuleType

from ..capabilities import build_descriptor
from ..connector_errors import ConnectorError
from . import gitlab, ironrag, sonarqube, youtrack
from .accounts import gitlab_connection, project_connection, sonarqube_connection


@dataclass(frozen=True, slots=True)
class Integration:
    source: ModuleType
    adapter: type
    fields: frozenset[str]
    account_scope: bool = False
    write_consent: bool = False
    context_read: bool = False
    secret_field: str = "token"


INTEGRATIONS = {
    "gitlab": Integration(
        gitlab, gitlab.GitLab, frozenset({"base_url"}), account_scope=True, context_read=True,
    ),
    "youtrack": Integration(
        youtrack, youtrack.YouTrack, frozenset({"base_url", "account_scope", "project_ids", "write"}),
        account_scope=True, write_consent=True, context_read=True,
    ),
    "ironrag": Integration(
        ironrag, ironrag.IronRAG, frozenset({"base_url", "library_refs"}), secret_field="api_key",
    ),
    "sonarqube": Integration(
        sonarqube, sonarqube.SonarQube, frozenset({"base_url", "write"}),
        account_scope=True, write_consent=True,
    ),
}

TOOLS = {}
for provider, integration in INTEGRATIONS.items():
    for name, tool in integration.source.TOOLS.items():
        if name in TOOLS or tool[0] != provider:
            raise ValueError(f"Invalid operation registration: {name}")
        TOOLS[name] = build_descriptor(name, tool)

RETRY_SAFE_READS = frozenset(name for spec in INTEGRATIONS.values() for name in spec.source.READS)
PROVIDER_METERED = frozenset(name for name, tool in TOOLS.items() if tool.inference_classification == "inference")
CONTEXT_PROVIDERS = tuple(name for name, spec in INTEGRATIONS.items() if spec.context_read)
ACCOUNT_WRITES = youtrack.ACCOUNT_WRITE_OPERATIONS
RESULT_PROJECTIONS = {"gitlab_repository_file": gitlab.repository_file_text}

READ_REFUSALS = {
    "gitlab_merge_request": "invalid_repair_branch",
    "sonarqube_project_status": "source_changed",
    "youtrack_article_read": "article_lines_unavailable",
}
_WRITE_REFUSALS = {
    **{("gitlab", gitlab.REFRESH_OPERATION, code): "refused" for code in gitlab.REFRESH_REFUSALS},
    ("youtrack", youtrack.CLAIM_OPERATION, "claim_refused"): "refused",
    ("gitlab", "gitlab_create_commit", "stale_before_image"): "stale_before_image",
    ("gitlab", "gitlab_create_commit", "commit_file_size_limit"): "refused",
    ("gitlab", "gitlab_create_commit", "commit_size_limit"): "refused",
}

PREFLIGHT_RETRY_WRITES = frozenset({
    "youtrack_issue_find_or_create", youtrack.CLAIM_OPERATION, youtrack.STOP_OPERATION, youtrack.SETTLE_OPERATION,
})


def write_refusal(provider: str, operation: str, error: ConnectorError) -> tuple[str, str, int | None] | None:
    """Return a public reason, required evidence basis and optional HTTP status."""
    if error.dispatched is not False:
        return None
    status = error.status_code
    if (provider == "youtrack" and operation in youtrack.WORK_OPERATIONS
            and type(status) is int and status in (401, 403)):
        return "provider_access_denied", "refused", status
    basis = _WRITE_REFUSALS.get((provider, operation, error.code))
    return (error.code, basis, None) if basis is not None else None


def public_settings(provider: str, credentials: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {"base_url": credentials.get("base_url")}
    if provider == "ironrag":
        libraries = credentials.get("library_refs")
        result["library_refs"] = list(libraries) if isinstance(libraries, (list, tuple)) else []
    elif provider == "youtrack":
        projects = credentials.get("project_ids")
        result["account_scope"] = "full" if credentials.get("account_scope") == "full" else None
        result["project_ids"] = list(projects) if isinstance(projects, list) else None
    else:
        result["account_scope"] = "full"
    if INTEGRATIONS[provider].write_consent:
        result["write"] = credentials.get("write") is True
    return result


def identity(provider: str, credentials: dict, read_only: bool) -> tuple[str, str | None, bool]:
    """Return display identity, scope and whether consent must be renewed."""
    if provider == "gitlab":
        try:
            gitlab_connection(credentials)
        except ConnectorError:
            return "Reconnect with explicit account-wide consent", None, True
        return "Connected GitLab account · all accessible projects and account operations", "full", False
    if provider == "sonarqube":
        try:
            account = sonarqube_connection(credentials)
        except ConnectorError:
            return "Reconnect with a dedicated account token", None, True
        access = "read and write" if account.write else "read only"
        return f"Account scope · {access}", "full", False
    if provider == "youtrack":
        try:
            project = project_connection(provider, credentials)
        except ConnectorError:
            return "Reconnect YouTrack with an explicit project scope", None, True
        if project.all_projects:
            access = "read and write" if project.write and not read_only else "read only"
            return f"All projects visible to this token · {access}", "full", False
    return "Integration token", None, False


def read_only_enforced(provider: str, credentials: dict) -> bool:
    if provider == "sonarqube":
        return not sonarqube_connection(credentials).write
    if provider == "youtrack":
        config = project_connection(provider, credentials)
        return config.all_projects and not config.write
    raise ValueError("This integration has no write consent setting.")


def account_write_allowed(provider: str, credentials: dict) -> bool:
    return project_connection(provider, credentials).write


def grant_allows(operation: str, product: Mapping[str, object]) -> bool:
    if operation == ironrag.MCP_OPERATION:
        return product.get("account_scope") == "full"
    if operation in youtrack.PROJECT_WRITE_OPERATIONS:
        shared = product.get("account_scope") == "full" and "project_id" not in product
        if (shared or operation in youtrack.WORK_OPERATIONS) and product.get("claim") is not True:
            return False
        return product.get("write") is True and (
            shared or bool(product.get("project_id") and not product.get("account_scope"))
        )
    if operation == "youtrack_issue_comment":
        return product.get("account_scope") == "full" or (
            product.get("write") is True and bool(product.get("project_id")) and not product.get("account_scope")
        )
    return operation not in youtrack.ACCOUNT_WRITE_OPERATIONS or product.get("account_scope") == "full"
