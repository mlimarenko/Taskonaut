"""Native app adapters. Credentials stay in this process, outside agent sandboxes."""
import asyncio
import html
import json
import re
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from typing import Awaitable, Callable, Literal, get_args
from urllib.parse import urlencode, urlsplit

import httpx
from pydantic import Field

from . import notion_tools, slack_tools
from .api_operations import API, VICTORIALOGS_INFERENCE_STREAM
from .api_operations import TOOLS as API_TOOLS
from .capabilities import CapabilityDescriptor, build_descriptor
from .connection_authority import (
    audit,
    connection_row,
    create_instance,
    instance_metadata,
    policy_record,
    record_check,
    refresh_connection,
    rename_instance,
)
from .connector_errors import ConnectorError
from .connector_schemas import (
    Args,
    CursorPage,
    LinearIssueId,
    LinearOptions,
    LinearUpdateIssue,
)
from .context_contracts import ContextRequirements
from .db import Store, database
from .github import TOOLS as GITHUB_TOOLS
from .github import GitHub
from .github_coding import READS as GITHUB_CODING_READS
from .gitlab import READS as GITLAB_READS
from .gitlab import TOOLS as GITLAB_TOOLS
from .gitlab import GitLab
from .glitchtip import READS as GLITCHTIP_READS
from .glitchtip import SCOPE as GLITCHTIP_SCOPE
from .glitchtip import TOOLS as GLITCHTIP_TOOLS
from .glitchtip import GlitchTip, glitchtip_connection, pkce_challenge, pkce_verifier
from .ironrag import READS as IRONRAG_READS
from .ironrag import TOOLS as IRONRAG_TOOLS
from .ironrag import IronRAG
from .knowledge_pages import BookStack, Confluence
from .kubernetes_operations import TOOLS as KUBERNETES_TOOLS
from .kubernetes_operations import Kubernetes
from .mcp_tools import toolbox_operation
from .monitoring import Grafana, Sentry, Zabbix
from .personal_slack import PersonalSlack
from .piping_mcp import TOOLS as PIPING_TOOLS
from .piping_mcp import PipingMCP, piping_mcp_connection
from .planfix import READS as PLANFIX_READS
from .planfix import TOOLS as PLANFIX_TOOLS
from .planfix import Planfix, planfix_connection
from .project_connections import project_connection, sonarqube_connection
from .promql import Prometheus, VictoriaMetrics
from .slack_origin import metadata as slack_metadata
from .slack_origin import verify_organization_installation
from .sonarqube import READS as SONARQUBE_READS
from .sonarqube import TOOLS as SONARQUBE_TOOLS
from .sonarqube import SonarQube
from .ssh_operations import SSH
from .ssh_operations import TOOLS as SSH_TOOLS
from .toolbox import TOOLS as TOOLBOX_TOOLS
from .toolbox import Toolbox
from .youtrack_tools import ACCOUNT_WRITE_OPERATIONS as YOUTRACK_ACCOUNT_WRITES
from .youtrack_tools import READS as YOUTRACK_READS
from .youtrack_tools import TOOLS as YOUTRACK_TOOLS
from .youtrack_tools import YouTrack

Provider = Literal["github", "linear", "notion", "slack", "gitlab", "youtrack", "ironrag", "glitchtip",
                   "ssh", "kubernetes", "api", "piping", "toolbox", "sonarqube", "planfix",
                   "sentry", "grafana", "victoriametrics", "prometheus", "zabbix", "bookstack", "confluence"]
PROVIDERS = get_args(Provider)
OAUTH_PROVIDERS = frozenset({"linear", "notion", "slack", "glitchtip"})
READ_SERVICES = {
    service.provider: service for service in (Sentry, Grafana, VictoriaMetrics, Prometheus, Zabbix, BookStack, Confluence)
}
SERVICE_TOOLS = {name: tool for service in READ_SERVICES.values() for name, tool in service.tools().items()}
SCOPED_ADAPTERS = {"gitlab": GitLab, "youtrack": YouTrack, "ironrag": IronRAG,
                    "ssh": SSH, "kubernetes": Kubernetes, "api": API,
                    "piping": PipingMCP, "sonarqube": SonarQube, "glitchtip": GlitchTip,
                    "planfix": Planfix, "toolbox": Toolbox, **READ_SERVICES}
ACCOUNT_SCOPED_ADAPTERS = {
    "sonarqube": sonarqube_connection,
    **{name: service.configuration for name, service in READ_SERVICES.items()},
}
INFRASTRUCTURE_PROVIDERS = ("ssh", "kubernetes", "api")


def connection_settings(provider: str, credentials: dict[str, object]) -> dict[str, object] | None:
    """Non-secret provider settings for the connection editor. Never the credential."""
    if provider == "ironrag":
        return {"base_url": credentials.get("base_url"), "library_refs": list(credentials.get("library_refs") or ())}
    if provider == "glitchtip":
        return {"base_url": credentials.get("base_url"),
                "project_refs": list(credentials.get("project_refs") or ())}
    if provider == "planfix":
        projects = credentials.get("project_numbers")
        return {"base_url": credentials.get("base_url"),
                "project_numbers": list(projects) if isinstance(projects, list) else None,
                **({"write": True} if credentials.get("write") is True else {})}
    if provider == "youtrack":
        projects = credentials.get("project_ids")
        return {
            "base_url": credentials.get("base_url"),
            "account_scope": credentials.get("account_scope") if credentials.get("account_scope") == "full" else None,
            "project_ids": list(projects) if isinstance(projects, list) else None,
            "write": credentials.get("write") is True,
        }
    if provider in {"gitlab", "piping"} or provider in ACCOUNT_SCOPED_ADAPTERS:
        settings: dict[str, object] = {"base_url": credentials.get("base_url"), "account_scope": "full"}
        if provider == "piping":
            settings["verification_device_id"] = credentials.get("verification_device_id")
        if provider == "sonarqube":
            settings["write"] = credentials.get("write") is True
        return settings
    if provider == "ssh":
        hosts = credentials.get("hosts")
        if not isinstance(hosts, list) or not hosts or not isinstance(hosts[0], dict):
            return None
        target = hosts[0]
        return {
            "host": target.get("host"), "port": target.get("port", 22), "username": target.get("username"),
            "known_hosts": target.get("known_hosts"), "read_units": list(target.get("read_units") or ()),
        }
    if provider == "kubernetes":
        namespaces = credentials.get("namespaces")
        return {
            "api_server": credentials.get("api_server"),
            "namespaces": list(namespaces) if isinstance(namespaces, list) else None,
            "kinds": list(credentials.get("kinds") or ()), "ca_pem": credentials.get("ca_pem"),
        }
    if provider == "api":
        paths = credentials.get("paths")
        return {
            "base_url": credentials.get("base_url"),
            "path_prefix": paths[0] if isinstance(paths, list) and paths else None,
        }
    return None


class Search(Args):
    query: str = Field(min_length=1)


class CursorSearch(CursorPage, Search):
    pass


class SlackSearch(Search):
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=100)


def slack_search_query(query: str) -> str:
    """Use Slack's channel mention syntax for bare channel-ID filters.

    Preserve quoted search text, including an unfinished quote, and leave all
    other filters intact. No channel lookup or broader retry is needed.
    """
    return re.sub(
        r'"(?:\\.|[^"\\])*(?:"|$)|(?<!\S)(-?in:)#?([CG][A-Z0-9]{7,30})(?=\s|$)',
        lambda match: f'{match[1]}<#{match[2]}>' if match[1] else match[0],
        query,
    )


class LinearIssue(Args):
    issue_id: LinearIssueId


class LinearIssueRead(LinearIssue, CursorPage):
    label_cursor: str = Field(default='', description="Independent label cursor; follow labels_next_arguments.")


class LinearComment(LinearIssue):
    body: str = Field(min_length=1)


class LinearCreateIssue(Args):
    team_id: str = Field(pattern=r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
    title: str = Field(min_length=1, max_length=250)
    description: str = Field(min_length=1)
    parent_id: LinearIssueId | None = Field(default=None, description="Optional parent issue identifier (e.g. LIT-9222) or UUID for a new sub-issue.")


class SlackChannel(CursorPage):
    channel: str = Field(pattern=r"^[CDG][A-Z0-9]{7,30}$")
    as_bot: bool = Field(default=False, description="Use true to verify a DM sent by slack_send. Reads the bot's conversation instead of the shared search account's conversation.")


class SlackThread(SlackChannel):
    thread_ts: str = Field(pattern=r"^\d{10,16}\.\d{1,9}$")


class SlackSend(Args):
    channel: str = Field(pattern=r"^(?:me|[CDGUW][A-Z0-9]{7,30})$", description="Use 'me' to DM the authenticated requester (the owner in an automation run), resolved through their verified Slack/Google account. Otherwise use a channel/conversation or Slack user ID. Do not reuse another person's DM ID.")
    text: str = Field(min_length=1, description="Message body only. The server adds the requesting person's name as 'Name: message'. Long bodies continue in replies at Slack's per-message limit; receipts identify each part.")


class NotionPage(Args):
    page_id: str = Field(pattern=r"^(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})$")


class NotionRead(NotionPage, CursorPage):
    pass


class NotionAppend(NotionPage):
    text: str = Field(min_length=1)


TOOLS = {
    **GITHUB_TOOLS,
    **GITLAB_TOOLS,
    **YOUTRACK_TOOLS,
    **IRONRAG_TOOLS,
    **GLITCHTIP_TOOLS,
    **PIPING_TOOLS,
    **TOOLBOX_TOOLS,
    **PLANFIX_TOOLS,
    **SONARQUBE_TOOLS,
    **SERVICE_TOOLS,
    **SSH_TOOLS,
    **KUBERNETES_TOOLS,
    **API_TOOLS,
    **notion_tools.TOOLS,
    **slack_tools.TOOLS,
    "linear_my_issues": CapabilityDescriptor("linear", False, CursorPage, "Read open Linear tickets assigned to the authenticated requester, using their verified work email. Follow next_arguments for every page. Never uses the shared connection owner as the assignee.", operation="linear_my_issues", remote_inference=False),
    "linear_teams": CapabilityDescriptor("linear", False, CursorPage, "List accessible Linear teams and their IDs. Follow next_arguments for every page. Use before creating an issue; ask if the right team is ambiguous.", operation="linear_teams", remote_inference=False),
    "linear_search": CapabilityDescriptor("linear", False, CursorSearch, "Search Linear issue titles by text. Follow next_arguments to exhaust results.", operation="linear_search", remote_inference=False),
    "linear_issue": CapabilityDescriptor("linear", False, LinearIssueRead, "Read a Linear issue's editable fields, relationship IDs and comments to reconcile updates. Follow next_arguments for comments and labels_next_arguments for labels; the two collections have independent cursors.", operation="linear_issue", remote_inference=False),
    "linear_comment": ("linear", True, LinearComment, "Add a comment to a Linear issue directly. No administrator approval step is required."),
    "linear_create_issue": ("linear", True, LinearCreateIssue, "Create a Linear ticket with title and Markdown description directly when the user requests it. Optionally set parent_id to create a sub-issue. To reparent an existing ticket, use linear_update_issue instead; do not create a replacement or substitute cross-links. Include relevant source links. No administrator approval step is required; do not retry an uncertain creation automatically. The connected Linear credential needs Create issues permission."),
    "linear_options": CapabilityDescriptor("linear", False, LinearOptions, "Discover valid team states (status IDs), members (assignees), labels, projects or cycles. Use linear_teams or linear_issue for team_id, select resource, and follow next_arguments. Names may be ambiguous; update using returned IDs.", operation="linear_options", remote_inference=False),
    "linear_update_issue": ("linear", True, LinearUpdateIssue, "Update supplied fields on an existing issue: title, description, state/status ID, assignee, priority, labels, project, cycle, due date or parent. Omitted fields stay unchanged. Null clears nullable fields; [] clears labels and 0 clears priority. Use linear_options for valid IDs. Parent-only calls remain supported. No administrator approval step is required. Verify with linear_issue before retrying an uncertain update."),
    "slack_search": CapabilityDescriptor("slack", False, SlackSearch, "Search Slack messages visible to the connected account. Use in:channel-name or in:<#CHANNEL_ID>; bare in:CHANNEL_ID is normalized. Follow next_arguments through all available pages; Slack's own search coverage applies.", operation="slack_search", remote_inference=False),
    "slack_channel": CapabilityDescriptor("slack", False, SlackChannel, "Read accessible channel history with cursor pagination. Replies require slack_thread. Use as_bot=true for the installed bot's own DM history. Follow next_arguments; coverage describes this collection, not a complete workspace mirror.", operation="slack_channel", remote_inference=False),
    "slack_thread": CapabilityDescriptor("slack", False, SlackThread, "Read a Slack thread with full cursor pagination. Follow next_arguments. To verify a bot DM sent with slack_send, use as_bot=true and the returned channel and ts as thread_ts.", operation="slack_thread", remote_inference=False),
    "slack_me": ("slack", False, Args, "Resolve the authenticated requester's verified Slack user ID, workspace, work email and name. Use when asked who the current user is or for their Slack recipient ID, including the owner of an automation run. No email or user ID argument is needed. Never infer the requester from the shared connection owner or a triggering message."),
    "slack_send": ("slack", True, SlackSend, "Send a Slack message as the Taskonaut app, prefixed with the current requester's name. For 'DM me' use channel='me'; the server resolves the requester's verified account and opens the bot's DM. Save channel='me' in automations that notify their owner. For an explicitly named other recipient, pass their Slack user ID. Requires the installed bot; never falls back to a user token. No administrator approval step is required."),
    "notion_search": CapabilityDescriptor("notion", False, CursorSearch, "Search Notion page titles visible to the integration (not full-text content). Follow next_arguments through all pages.", operation="notion_search", remote_inference=False),
    "notion_page": CapabilityDescriptor("notion", False, NotionRead, "Read children of a Notion page or block. Follow next_arguments through all pages. For every has_children block, call again with its ID as page_id; descendant reads are explicit and have independent cursors.", operation="notion_page", remote_inference=False),
    "notion_append": ("notion", True, NotionAppend, "Append a paragraph to a Notion page directly. No administrator approval step is required."),
}
CONTEXT_OPERATIONS = {f'{provider}_context_read': provider for provider in ('gitlab', 'github', 'youtrack')}
TOOLS.update({
    name: CapabilityDescriptor(provider, False, ContextRequirements,
                               'Collect selected context facets with explicit bounds, source identities and gaps.',
                               operation=name, remote_inference=False)
    for name, provider in CONTEXT_OPERATIONS.items()
})
TOOLS = {name: build_descriptor(name, spec) for name, spec in TOOLS.items()}

# Explicit broker-request replay contract, separate from connection write policy.
# Metadata/identity caches may refresh; no action or context selection is replayed.
# github_checkout here only resolves metadata, before the sandbox changes files.
RETRY_SAFE_READS = frozenset({
    *GITLAB_READS, *YOUTRACK_READS,
    *IRONRAG_READS, *GLITCHTIP_READS, *SONARQUBE_READS, *PLANFIX_READS,
    *SERVICE_TOOLS,
    *notion_tools.READS, *slack_tools.READS, 'linear_options',
    *GITHUB_CODING_READS,
    'github_rulesets', 'github_ruleset', 'github_repositories', 'github_repository',
    'github_checkout', 'github_pull_request', 'github_pull_request_comments',
    'github_ci_checks', 'github_workflow_runs', 'github_workflow_jobs', 'github_job_logs',
    'linear_my_issues', 'linear_teams', 'linear_search', 'linear_issue',
    'slack_search', 'slack_thread', 'slack_channel', 'slack_me', 'notion_search', 'notion_page',
    'ssh_identity', 'ssh_service_status', 'ssh_journal',
    'kubernetes_get', 'kubernetes_service_routing', 'kubernetes_cronjob_run_status',
    'kubernetes_list', 'kubernetes_logs', 'api_read', VICTORIALOGS_INFERENCE_STREAM,
})


def paged(data, arguments, *, scope, has_more, cursor=None, page=None):
    """Preserve provider payloads and make collection coverage actionable."""
    next_arguments = None
    if has_more and cursor and cursor != arguments.get('cursor'):
        next_arguments = {**arguments, 'cursor': cursor}
    elif has_more and page is not None and page > arguments.get('page', 0):
        next_arguments = {**arguments, 'page': page}
    warning = ''
    if has_more is None:
        warning = 'The provider did not report pagination coverage.'
    elif has_more and not next_arguments:
        warning = 'The provider reported more items without a usable continuation. Coverage is incomplete.'
    return {**data, 'next_arguments': next_arguments,
            'coverage': {'scope': scope, 'has_more': has_more, 'warning': warning,
                         'consistency': 'live provider pages; concurrent changes may affect enumeration'}}


def linear_page(data, args, collection, scope):
    info = (collection or {}).get('pageInfo', {})
    return paged(data, args, scope=scope, has_more=info.get('hasNextPage'), cursor=info.get('endCursor'))


def infrastructure_summary(provider, credentials):
    """Describe the admitted target envelope without exposing credentials."""
    def strings(key):
        value = credentials.get(key)
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
    if provider == 'ssh':
        hosts = [item.get('host') for item in credentials.get('hosts') or []
                 if isinstance(item, dict) and isinstance(item.get('host'), str)]
        return f"SSH targets: {', '.join(hosts)}" if hosts else 'SSH connection'
    if provider == 'kubernetes':
        namespaces = strings('namespaces')
        return (f"Kubernetes namespaces: {', '.join(namespaces)}" if namespaces
                else 'Kubernetes connection')
    paths = strings('paths')
    return f"API path prefixes: {', '.join(paths)}" if paths else 'API connection'


def _expires_soon(credentials):
    expires = credentials.get("expires_at", 0)
    return bool(expires and expires < time.time() + 90)


# Dispatch authorization re-verifies the admitted administrator and the exact
# instance before every provider transport. A fenced credential rotation owns
# that instance's Store transaction, so it cannot reenter the Store for the
# per-transport recheck: it runs the published authorization once before taking
# the fence, and marks its own transport as already authorized.
_FENCED_TRANSPORT: ContextVar[bool] = ContextVar("taskonaut_fenced_credential_transport", default=False)
_DISPATCH_AUTHORIZATION: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "taskonaut_dispatch_authorization", default=None,
)


@contextmanager
def dispatch_authorization(authorize):
    """Publish this invocation's authorization to a fenced credential rotation."""
    marker = _DISPATCH_AUTHORIZATION.set(authorize)
    try:
        yield
    finally:
        _DISPATCH_AUTHORIZATION.reset(marker)


def published_dispatch_authorization() -> Callable[[], Awaitable[None]] | None:
    """The current invocation's dispatch authorization, if this context is dispatched."""
    return _DISPATCH_AUTHORIZATION.get()


@contextmanager
def fenced_credential_transport():
    """Mark one credential-rotation transport as authorized before its fence."""
    marker = _FENCED_TRANSPORT.set(True)
    try:
        yield
    finally:
        _FENCED_TRANSPORT.reset(marker)


def fenced_transport() -> bool:
    """Whether the current transport is a fenced credential rotation, not dispatch."""
    return _FENCED_TRANSPORT.get()


class Connectors:
    def __init__(self, store: Store, security, settings):
        self.store, self.security, self.settings = store, security, settings
        self.locks = defaultdict(asyncio.Lock)
        self.github = GitHub(store, security, settings, self)
        for provider, adapter in SCOPED_ADAPTERS.items():
            setattr(self, provider, adapter(self))
        self.slack_identities = None
        self.personal_slack = PersonalSlack(store, security, settings, self)

    def check_execution(self, run):
        if not run:
            return
        fresh = self.store.run(run['id'])
        if (not fresh or fresh['deleted_at'] or fresh['deletion_requested_at']
                or fresh['status'] not in {'running', 'reconnecting', 'awaiting_approval'}
                or any(fresh[key] != run[key] for key in ('token_hash', 'active_user_id', 'active_message_id'))):
            raise ConnectorError('The executing session changed. No further action was sent.',
                                 code='execution_changed', dispatched=False)
        return fresh

    def instance(self, instance_id, *, connection=None):
        return instance_metadata(connection_row(self.store, instance_id, connection=connection))

    def create_instance(self, provider, name):
        if provider not in PROVIDERS:
            raise ConnectorError("This connector provider is unavailable.", code="unknown_provider", dispatched=False)
        return create_instance(self.store, provider, name)

    def rename_instance(self, instance_id, name):
        return rename_instance(self.store, instance_id, name)

    def connection_revision(self, instance_id, *, connection=None):
        return connection_row(self.store, instance_id, connection=connection)['encrypted']

    def guard(self, name, run, generation, *, instance_id, as_bot=False):
        """Recheck after preflight awaits and immediately before external actions."""
        fresh = self.check_execution(run)
        if (not self.allowed(name, run=run, instance_id=instance_id, as_bot=as_bot)
                or self.instance(instance_id)['generation'] != generation
                or (fresh and instance_id not in fresh['plugins'])):
            raise ConnectorError('The connection or session selection changed. No further action was sent.',
                                 code='access_changed', dispatched=False)

    def configured_oauth(self, provider):
        if provider == "glitchtip":
            # Public native client: an OAuth client ID and the exact MCP resource,
            # never a client secret, DCR or a guessed endpoint.
            return bool(getattr(self.settings, "glitchtip_client_id", "")
                        and getattr(self.settings, "glitchtip_mcp_url", ""))
        if provider not in PROVIDERS or provider in SCOPED_ADAPTERS:
            return False
        if provider == 'github':
            return True
        return bool(getattr(self.settings, f"{provider}_client_id") and getattr(self.settings, f"{provider}_client_secret"))

    def list(self):
        result = []
        for row in self.store.rows("SELECT * FROM connections ORDER BY provider,name,instance_id"):
            instance_id, provider = row["instance_id"], row["provider"]
            if provider not in PROVIDERS:
                continue
            connected = row["encrypted"] is not None
            credentials = self._decrypt(row) if connected else {}
            policy = self._policy_for(row)
            identity = ("Shared user OAuth" if provider == "slack" else "OAuth connection") if credentials.get("kind") == "oauth" else ("Personal API key" if provider == "linear" else "Integration token")
            if provider == 'slack':
                identity = 'Taskonaut bot sends · shared user reads' if credentials.get('bot', {}).get('access_token') else 'Shared user reads · bot required to send'
            if provider == 'github':
                identity = 'Organization GitHub App'
            if provider in INFRASTRUCTURE_PROVIDERS and connected:
                identity = infrastructure_summary(provider, credentials)
            account_scope = None
            reconnect_required = False
            if provider == "toolbox" and connected:
                identity = "MCP Toolbox"
            if provider == "piping" and connected:
                try:
                    piping_mcp_connection(credentials)
                    identity = 'Piping · token permissions'
                except ConnectorError:
                    reconnect_required = True
                    identity = 'Reconnect to delegate the Piping token permissions'
            elif provider == 'glitchtip' and connected:
                try:
                    glitchtip_connection(credentials)
                    identity = 'GlitchTip MCP · read-only error groups'
                except ConnectorError:
                    reconnect_required = True
                    identity = 'Reconnect GlitchTip with the read-only OAuth grant'
            elif provider == 'planfix' and connected:
                try:
                    planfix_connection(credentials)
                    identity = ('Planfix REST · read-only project scope' if policy['read_only']
                                else 'Planfix REST · read and post comments in one project')
                except ConnectorError:
                    reconnect_required = True
                    identity = 'Reconnect Planfix with an explicit project scope'
            elif provider == 'gitlab' and connected:
                from .project_connections import gitlab_connection

                try:
                    gitlab_connection(credentials)
                    account_scope = 'full'
                    identity = 'Connected GitLab account · all accessible projects and account operations'
                except ConnectorError:
                    reconnect_required = True
                    identity = 'Reconnect with explicit account-wide consent'
            elif provider in ACCOUNT_SCOPED_ADAPTERS and connected:
                try:
                    account = ACCOUNT_SCOPED_ADAPTERS[provider](credentials)
                    account_scope = 'full'
                    identity = ('Account scope · read and write' if getattr(account, 'write', False)
                                else 'Account scope · read only')
                except ConnectorError:
                    reconnect_required = True
                    identity = 'Reconnect with a dedicated account token'
            if provider == "youtrack" and connected:
                # Scope text follows the stored credential, not the policy row:
                # an account-wide enrollment is one grant whether or not its
                # explicit write consent is present.
                try:
                    account = project_connection(provider, credentials)
                except ConnectorError:
                    reconnect_required = True
                    identity = 'Reconnect YouTrack with an explicit project scope'
                else:
                    if account.all_projects:
                        account_scope = "full"
                        identity = ("All projects visible to this token · read and write"
                                    if account.write and not policy["read_only"]
                                    else "All projects visible to this token · read only")
            details = {}
            if provider == "github":
                github = self.github.for_instance(instance_id)
                details = {"repositories": github.repository_options(credentials),
                           "app_registered": bool(github.app_config())}
            result.append({"id": instance_id, "provider": provider, "name": row["name"], "generation": row["generation"],
                           "connected": connected, "scope": "organization",
                           "oauth_configured": self.configured_oauth(provider),
                           "label": row["label"], "updated_at": row["updated_at"],
                           "identity": identity if connected else "Not connected", **policy,
                           "account_scope": account_scope, "reconnect_required": reconnect_required,
                           "settings": connection_settings(provider, credentials) if connected else None,
                           **details,
                           "tools": [{"name": name, "write": spec[1], "requires_approval": False, "description": spec[3],
                                      "excluded": name in policy["excluded_tools"]}
                                     for name, spec in TOOLS.items() if spec[0] == provider
                                     and (provider != "toolbox" or name == toolbox_operation(policy["read_only"]))]})
        return result

    def _decrypt(self, row):
        return json.loads(self.security.decrypt(row["encrypted"]))

    def policy(self, instance_id, *, connection=None):
        return self._policy_for(connection_row(self.store, instance_id, connection=connection), connection=connection)

    def _policy_for(self, row, *, connection=None):
        policy = policy_record(self.store, row, connection=connection)
        if row["provider"] == "toolbox" and policy["excluded_tools"]:
            # An excluded Toolbox adapter is an unavailable connection, even after republication.
            policy.update(enabled=False, excluded_tools=[])
        enforced = self._read_only_enforced(row)
        return {**policy, "read_only": enforced or policy["read_only"], "read_only_enforced": enforced}

    def read_only_enforced(self, instance_id, *, connection=None):
        return self._read_only_enforced(connection_row(self.store, instance_id, connection=connection))

    def _read_only_enforced(self, row):
        provider = row["provider"]
        if provider in READ_SERVICES:
            return True
        if provider == "planfix":
            if row["encrypted"] is None:
                return True
            try:
                return not planfix_connection(self._decrypt(row)).write
            except ConnectorError:
                return True
        if row["encrypted"] is None:
            return False
        if provider == "sonarqube":
            try:
                return not sonarqube_connection(self._decrypt(row)).write
            except ConnectorError:
                return True
        if provider == "youtrack":
            try:
                config = project_connection(provider, self._decrypt(row))
            except ConnectorError:
                return True
            return config.all_projects and not config.write
        return provider == "glitchtip"

    def allowed(self, name, run=None, *, instance_id, as_bot=False):
        if run is not None and 'plugins' in run and instance_id not in run['plugins']:
            return False
        return self.organization_allowed(name, instance_id=instance_id)

    def organization_allowed(self, name, *, instance_id, connection=None):
        """Organization catalog policy, without personal-account selection."""
        provider, write, _, _ = TOOLS[name]
        row = connection_row(self.store, instance_id, connection=connection)
        if row["provider"] != provider:
            return False
        return self._organization_allowed(name, write, row, self._policy_for(row, connection=connection))

    def _organization_allowed(self, name, write, row, policy):
        if (row["encrypted"] is None or not policy["enabled"] or name in policy["excluded_tools"]
                or (write and policy["read_only"])
                or (row["provider"] == "toolbox" and name != toolbox_operation(policy["read_only"]))):
            return False
        if name in YOUTRACK_ACCOUNT_WRITES:
            try:
                return project_connection(row["provider"], self._decrypt(row)).write
            except ConnectorError:
                return False
        return True

    def audit(self, instance_id, action, *, connection=None):
        audit(self.store, instance_id, action, connection=connection)

    def record_check(self, instance_id, status, *, expected_generation=None, connection=None):
        record_check(self.store, instance_id, status, expected_generation=expected_generation, connection=connection)

    def _for_provider(self, instance_id, provider, *, connection=None):
        row = connection_row(self.store, instance_id, connection=connection)
        if row["provider"] != provider:
            raise ConnectorError("The selected connection is for a different provider.",
                                 code="connection_provider_mismatch", dispatched=False)
        return row

    def _require_credentials(self, row):
        if row["encrypted"] is None:
            raise ConnectorError("Authorize this instance in Connections first.",
                                 code="connection_disconnected", dispatched=False)
        return self._decrypt(row)

    async def credentials(self, instance_id):
        row = await database(connection_row, self.store, instance_id)
        credentials = self._require_credentials(row)
        if not _expires_soon(credentials):
            return credentials
        if row["provider"] == "slack":
            from .slack_token_refresh import refresh_slack_token
            return await database(refresh_slack_token, self, instance_id, row)
        async with self.locks[instance_id]:
            current = await database(connection_row, self.store, instance_id)
            if current["generation"] != row["generation"]:
                raise ConnectorError("The connection changed while refreshing.", code="access_changed", dispatched=False)
            credentials = self._require_credentials(current)
            if not _expires_soon(credentials):
                return credentials
            provider = current["provider"]
            if not credentials.get("refresh_token"):
                raise ConnectorError(f"The {provider.title()} connection expired. Reconnect it.", dispatched=False)
            fresh = await self.exchange(provider, refresh_token=credentials["refresh_token"],
                                        base_url=credentials.get("base_url") if provider == "glitchtip" else None)
            return await database(refresh_connection, self.store, self.security, instance_id, current, fresh)

    def slack_installation(self, instance_id, *, connection=None):
        row = self._for_provider(instance_id, "slack", connection=connection)
        if row["encrypted"] is None:
            return {}
        credentials = self._decrypt(row)
        bot = credentials.get("bot", {})
        return {"instance_id": instance_id, "generation": row["generation"],
                 "installed": bool(bot.get("access_token")), "team_id": bot.get("team", {}).get("id"),
                 "user_id": bot.get("bot_user_id"), "bot_id": bot.get("bot_id"), "app_id": bot.get("app_id"), "scopes": bot.get("scope", "").split(",")}

    async def slack_bot_token(self, instance_id, *, expected_generation=None, expected_epoch=None):
        """One bot token; optional captured epoch refuses a replacement install.

        Both captured values travel together. A generation mismatch is refused
        before decryption, and an epoch mismatch before any token use or refresh.
        """
        if (expected_generation is None) != (expected_epoch is None):
            raise ConnectorError("The Slack connection changed.", code="access_changed", dispatched=False)
        row = await database(self._for_provider, instance_id, "slack")
        if expected_generation is not None and row["generation"] != expected_generation:
            raise ConnectorError("The Slack connection changed.", code="access_changed", dispatched=False)
        credentials = self._decrypt(row) if row["encrypted"] is not None else {}
        if expected_generation is not None:
            from .connection_authority import authority

            if row["encrypted"] is None or authority(credentials, row["encrypted"]) != expected_epoch:
                raise ConnectorError("The Slack connection changed.", code="access_changed", dispatched=False)
        bot = credentials.get("bot", {})
        if not bot.get("access_token"):
            raise ConnectorError("Reconnect Slack to install the workspace bot.", dispatched=False)
        if _expires_soon(bot):
            from .slack_token_refresh import refresh_slack_token
            credentials = await database(refresh_slack_token, self, instance_id, row, bot=True)
            bot = credentials["bot"]
        return bot["access_token"]

    async def request(self, method, url, *, allowed_errors=(), **kwargs):
        dispatched = False
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                dispatched = True
                response = await client.request(method, url, **kwargs)
                if response.status_code >= 400:
                    retry_after = response.headers.get('retry-after', '')
                    raise ConnectorError(f"App request failed ({response.status_code}). Check access, scopes, or rate limits.",
                        code='rate_limited' if response.status_code == 429 else 'access_denied' if response.status_code in {401, 403} else 'provider_http_error',
                        dispatched=True, rejected=400 <= response.status_code < 500,
                        status_code=response.status_code, retryable=response.status_code == 429 or response.status_code >= 500,
                        retry_after=float(retry_after) if retry_after.replace('.', '', 1).isdigit() else None)
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError('Expected a provider object.')
                if data.get("ok") is False and data.get("error") not in allowed_errors:
                    # Slack error codes are identifiers, never arbitrary body text.
                    code = data.get('error', '')
                    code = code if isinstance(code, str) and re.fullmatch(r'[a-z_]+', code) else 'provider_rejected'
                    raise ConnectorError("The app rejected this operation. Check the connection and its permissions.", code=code, dispatched=True, rejected=True)
                if data.get('errors'):
                    raise ConnectorError('The app returned GraphQL errors. Read the destination to verify any mutation.',
                                         code='graphql_errors', dispatched=True)
                return data
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ConnectorError('Could not connect to the app. No request was sent.',
                                 code='connection_unavailable', dispatched=False, retryable=True) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ConnectorError('The app response was not received or could not be decoded.',
                                 code='response_unavailable', dispatched=dispatched, retryable=True) from exc

    async def verify(self, provider, credentials):
        if provider not in PROVIDERS:
            raise ConnectorError("This connector provider is unavailable.", code="unknown_provider", dispatched=False)
        if provider in SCOPED_ADAPTERS:
            return await getattr(self, provider).verify(credentials)
        if provider == 'github':
            raise ConnectorError("Verify the App on the selected GitHub instance.", dispatched=False)
        token = credentials["access_token"]
        headers = self.headers(provider, credentials)
        if provider == "linear":
            result = await self.request("POST", "https://api.linear.app/graphql", headers=headers, json={"query": "{ viewer { id name organization { name } } }"})
            return result["data"]["viewer"]["organization"]["name"]
        if provider == "slack":
            result = await self.request("POST", "https://slack.com/api/auth.test", headers={"Authorization": f"Bearer {token}"})
            await verify_organization_installation(self, credentials, result)
            return result.get("team", "Slack workspace")
        result = await self.request("GET", "https://api.notion.com/v1/users/me", headers=headers)
        return result.get("bot", {}).get("workspace_name") or result.get("name") or "Notion workspace"

    @staticmethod
    def headers(provider, credentials):
        token = credentials["access_token"]
        # Linear personal API keys use the raw token; OAuth uses Bearer.
        authorization = token if provider == "linear" and credentials.get("kind") == "personal" else f"Bearer {token}"
        headers = {"Authorization": authorization}
        if provider == "notion":
            headers["Notion-Version"] = "2025-09-03"
        return headers

    async def my_linear_issues(self, run, arguments=None, *, instance_id):
        generation = self._for_provider(instance_id, 'linear')['generation']
        args = CursorPage.model_validate(arguments or {}).model_dump()
        user_id = run.get('active_user_id') or run.get('owner_id')
        rows = self.store.rows("""SELECT COALESCE(linked.email,u.email) AS email,
            COALESCE(linked.kind,u.kind) AS kind FROM users u
            LEFT JOIN users linked ON linked.id=u.linked_user_id WHERE u.id=?""", (user_id,))
        if not rows or rows[0]['kind'] not in {'google', 'cloudflare', 'oidc'} or not rows[0]['email']:
            raise ConnectorError('Use organization sign-in or link your Slack identity before using My Linear tickets.', dispatched=False)
        if not self.settings.organization_identity_allowed(rows[0]['email']):
            raise ConnectorError('Your work email is no longer allowed in this workspace.', dispatched=False)
        self.guard('linear_my_issues', run, generation, instance_id=instance_id)
        headers = self.headers('linear', await self.credentials(instance_id))
        query = """query($email:String!,$first:Int!,$after:String){issues(first:$first,after:$after,filter:{assignee:{email:{eq:$email}},
            state:{type:{nin:["completed","canceled"]}}}){
            nodes{id identifier title description url priority updatedAt state{name type} team{key name}}
            pageInfo{hasNextPage endCursor}}}"""
        self.guard('linear_my_issues', run, generation, instance_id=instance_id)
        result = await self.request('POST', 'https://api.linear.app/graphql', headers=headers,
                                    json={'query': query, 'variables': {'email': rows[0]['email'], 'first': args['page_size'], 'after': args['cursor'] or None}})
        self.guard('linear_my_issues', run, generation, instance_id=instance_id)
        data = result['data']
        return linear_page(data, args, data.get('issues'), 'requester open issues')

    async def linear_issue_uuid(self, issue_id, run=None, *, instance_id):
        # Resolve identifiers and UUIDs alike before using relationship inputs.
        try:
            data = await self.call("linear_issue", {"issue_id": issue_id}, run=run, instance_id=instance_id)
        except ConnectorError as exc:
            raise ConnectorError('Could not resolve the Linear issue. No mutation was sent.',
                                 code=exc.code, dispatched=False, retryable=exc.retryable,
                                 status_code=exc.status_code, retry_after=exc.retry_after) from exc
        issue = data.get("issue") or {}
        if not isinstance(issue, dict) or not issue.get("id"):
            raise ConnectorError("Linear issue not found or not accessible.", dispatched=False)
        return issue["id"]

    async def call(self, name, arguments, *, instance_id, run=None, personal_owner=None):
        if name == 'linear_my_issues':
            raise ConnectorError('My Linear tickets requires an authenticated session owner.', dispatched=False)
        provider, write, schema, _ = TOOLS[name]
        validated = schema.model_validate(arguments)
        args = validated.model_dump()
        as_bot = args.get("as_bot", False)
        slack_user_read = name in {'slack_search', 'slack_thread', 'slack_channel'} and not as_bot
        selection = None

        def check_personal_policy():
            policy = self.personal_slack.policy(personal_owner, instance_id)
            if not policy or not policy['enabled'] or name in policy['excluded_tools']:
                raise ConnectorError('The personal Slack grant is unavailable.', code='access_changed', dispatched=False)

        if personal_owner is not None:
            if (not slack_user_read
                    or (run is not None and self.personal_slack.selected_owner(run) != personal_owner)):
                raise ConnectorError('This operation did not select that personal Slack grant.',
                                     code='connection_provider_mismatch', dispatched=False)
            metadata = self.personal_slack.instance(personal_owner, instance_id)
            if not metadata or not metadata['connected']:
                raise ConnectorError('This operation did not select a connected personal Slack grant.',
                                     code='connection_provider_mismatch', dispatched=False)
            check_personal_policy()
            selection = await self.personal_slack.select(run, name, instance_id=instance_id)
            if not selection.personal or selection.owner != personal_owner or selection.instance != instance_id:
                raise ConnectorError('The personal Slack grant changed.', code='access_changed', dispatched=False)
        else:
            generation = self._for_provider(instance_id, provider)["generation"]

        def check():
            if selection is None:
                self.guard(name, run, generation, instance_id=instance_id, as_bot=as_bot)
                return
            self.personal_slack.recheck(selection)
            check_personal_policy()

        check()
        if provider in SCOPED_ADAPTERS:
            adapter = copy(getattr(self, provider))
            request = adapter.request

            async def guarded_request(*args, **kwargs):
                check()
                result = await request(*args, **kwargs)
                if not write:
                    check()
                return result

            adapter.request = guarded_request
            return await adapter.call(name, validated.model_dump(exclude_unset=True),
                                      instance_id=instance_id, run=run)
        if name == 'slack_send':
            return await self.slack_send(args, run, instance_id=instance_id, generation=generation)
        if name in slack_tools.TOOLS:
            return await slack_tools.call(self, name, args, run, instance_id=instance_id, generation=generation)
        if name == 'slack_me':
            return await self.slack_identities.requester(run, instance_id=instance_id)
        if provider == 'github':
            raise ConnectorError("Select a GitHub repository for this operation.", dispatched=False)
        if name in {'slack_thread', 'slack_channel'} and as_bot:
            headers = {'Authorization': f'Bearer {await self.slack_bot_token(instance_id)}'}
            if args['channel'].startswith('D') and 'im:history' not in self.slack_installation(instance_id).get('scopes', []):
                raise ConnectorError('Reconnect Slack with the Taskonaut bot im:history permission to read its DMs.', dispatched=False)
        else:
            headers = self.headers(provider, selection.credentials if selection else await self.credentials(instance_id))
        check()
        if name in notion_tools.TOOLS:
            return await notion_tools.call(self, name, args, headers, check=check)
        if provider == "linear":
            issue_fields = """id identifier title description url priority dueDate updatedAt
                team{id key name} state{id name type} assignee{id name email}
                project{id name} cycle{id number name} parent{id identifier title url}
                labels(first:100){nodes{id name} pageInfo{hasNextPage endCursor}}"""
            if name == "linear_teams":
                query = "query($first:Int!,$after:String){teams(first:$first,after:$after){nodes{id name key} pageInfo{hasNextPage endCursor}}}"
                variables = {'first': args['page_size'], 'after': args['cursor'] or None}
            elif name == "linear_options":
                fields = {'states': 'id name type', 'members': 'id name email active',
                          'labels': 'id name', 'projects': 'id name url',
                          'cycles': 'id number name startsAt endsAt'}[args['resource']]
                # Resource/fields are selected from finite server-owned maps.
                query = ("query($team:String!,$first:Int!,$after:String){team(id:$team){id "
                         + args['resource'] + "(first:$first,after:$after){nodes{" + fields
                         + "} pageInfo{hasNextPage endCursor}}}}")
                variables = {'team': args['team_id'], 'first': args['page_size'], 'after': args['cursor'] or None}
            elif name == "linear_create_issue":
                query = "mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{id identifier title description url parent{id identifier title url}}}}"
                variables = {"input": {"teamId": args["team_id"], "title": args["title"], "description": args["description"]}}
                if args["parent_id"] is not None:
                    variables["input"]["parentId"] = await self.linear_issue_uuid(args["parent_id"], run, instance_id=instance_id)
            elif name == "linear_update_issue":
                issue_id = await self.linear_issue_uuid(args["issue_id"], run, instance_id=instance_id)
                patch = {}
                mapping = {'title': 'title', 'description': 'description', 'state_id': 'stateId',
                           'assignee_id': 'assigneeId', 'priority': 'priority', 'label_ids': 'labelIds',
                           'project_id': 'projectId', 'cycle_id': 'cycleId', 'due_date': 'dueDate'}
                for key, field in mapping.items():
                    if key in args:
                        patch[field] = args[key]
                if 'parent_id' in args:
                    parent_id = (await self.linear_issue_uuid(args["parent_id"], run, instance_id=instance_id)
                                 if args["parent_id"] is not None else None)
                    if issue_id == parent_id:
                        raise ConnectorError("A Linear issue cannot be its own parent.", dispatched=False)
                    patch['parentId'] = parent_id
                query = "mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success issue{" + issue_fields + "}}}"
                variables = {"id": issue_id, "input": patch}
            elif name == "linear_search":
                query = "query($q:String!,$first:Int!,$after:String){issues(filter:{title:{containsIgnoreCase:$q}},first:$first,after:$after){nodes{id identifier title url state{name}} pageInfo{hasNextPage endCursor}}}"
                variables = {"q": args["query"], 'first': args['page_size'], 'after': args['cursor'] or None}
            elif name == "linear_issue":
                read_fields = issue_fields.replace('labels(first:100)', 'labels(first:$first,after:$labelAfter)')
                query = "query($id:String!,$first:Int!,$after:String,$labelAfter:String){issue(id:$id){" + read_fields + " comments(first:$first,after:$after){nodes{id body url createdAt user{id name}} pageInfo{hasNextPage endCursor}}}}"
                variables = {"id": args["issue_id"], 'first': args['page_size'], 'after': args['cursor'] or None,
                             'labelAfter': args['label_cursor'] or None}
            else:
                # commentCreate expects the issue UUID; issue(id:) resolves LIT-123 too.
                issue_id = await self.linear_issue_uuid(args["issue_id"], run, instance_id=instance_id)
                query = "mutation($input:CommentCreateInput!){commentCreate(input:$input){success comment{id body url}}}"
                variables = {"input": {"issueId": issue_id, "body": args["body"]}}
            # Relationship resolution can await multiple reads. Recheck the write
            # policy in case the connection changed while those were in flight.
            check()
            result = await self.request("POST", "https://api.linear.app/graphql", headers=headers, json={"query": query, "variables": variables})
            data = result["data"]
            if name == "linear_comment" and not data.get("commentCreate", {}).get("success"):
                raise ConnectorError("Linear did not confirm the comment was created.", dispatched=True)
            if name == "linear_create_issue" and not data.get("issueCreate", {}).get("success"):
                raise ConnectorError("Linear did not confirm the issue was created. Verify it before retrying; the credential needs Create issues permission.", dispatched=True)
            if name == "linear_update_issue":
                update = data.get("issueUpdate") or {}
                updated_issue = update.get("issue") or {}
                confirmed = update.get('success') and updated_issue.get('id') == issue_id
                for field, value in patch.items():
                    if field == 'labelIds':
                        labels = updated_issue.get('labels') or {}
                        confirmed = (confirmed and 'labels' in updated_issue
                                     and not labels.get('pageInfo', {}).get('hasNextPage', True)
                                     and {item['id'] for item in labels.get('nodes', [])} == set(value))
                    elif field.endswith('Id'):
                        relation = field[:-2]
                        confirmed = confirmed and relation in updated_issue and (updated_issue.get(relation) or {}).get('id') == value
                    elif field == 'description':
                        confirmed = confirmed and field in updated_issue and (updated_issue[field] or '') == (value or '')
                    else:
                        confirmed = confirmed and field in updated_issue and updated_issue[field] == value
                if not confirmed:
                    raise ConnectorError("Linear did not confirm the requested update. Read the issue to verify supplied fields before retrying.", dispatched=True)
            if name == 'linear_options':
                check()
                team = data.get('team') or {}
                if not team.get('id'):
                    raise ConnectorError('Linear team not found or inaccessible.', dispatched=False)
                return linear_page(data, args, team.get(args['resource']), f"team {args['resource']}")
            if name in {'linear_teams', 'linear_search', 'linear_issue'}:
                check()
                collection = (data.get('issue') or {}).get('comments') if name == 'linear_issue' else data.get('teams' if name == 'linear_teams' else 'issues')
                result = linear_page(data, args, collection, 'issue comments' if name == 'linear_issue' else name)
                if name == 'linear_issue':
                    labels = linear_page({}, {**args, 'cursor': args['label_cursor']},
                                         (data.get('issue') or {}).get('labels'), 'issue labels')
                    continuation = labels['next_arguments']
                    result.update(labels_next_arguments={**args, 'label_cursor': continuation['cursor']} if continuation else None,
                                  labels_coverage=labels['coverage'])
                return result
            return data
        if provider == "slack":
            endpoint, method, payload = {
                "slack_search": ("search.messages", "GET", {"query": slack_search_query(args.get("query", "")), "count": args.get('page_size'), 'page': args.get('page'), "highlight": False}),
                "slack_thread": ("conversations.replies", "GET", {"channel": args.get("channel"), "ts": args.get("thread_ts"), "limit": args.get('page_size')}),
                "slack_channel": ("conversations.history", "GET", {"channel": args.get("channel"), "limit": args.get('page_size')}),
            }[name]
            if args.get('cursor'):
                payload['cursor'] = args['cursor']
            check()
            try:
                data = await self.request(method, f"https://slack.com/api/{endpoint}", headers=headers, params=payload)
            except ConnectorError:
                if selection is not None:
                    self.personal_slack.record_error(selection.owner, instance_id, selection.revision)
                    raise ConnectorError('Personal Slack read failed. Retry or reconnect personal Slack in Settings > Personal Slack.') from None
                raise
            check()
            if name == 'slack_search':
                messages = data.get('messages', {})
                paging = messages.get('paging', {})
                pages = paging.get('pages', messages.get('pagination', {}).get('page_count'))
                return paged(data, args, scope='search matches', has_more=args['page'] < pages if isinstance(pages, int) else None,
                             page=args['page'] + 1)
            return paged(data, args, scope='thread' if name == 'slack_thread' else 'channel roots',
                         has_more=data.get('has_more'), cursor=data.get('response_metadata', {}).get('next_cursor'))
        if provider != "notion":
            raise ConnectorError("This connector operation is unavailable.", dispatched=False)
        if name == "notion_search":
            payload = {'query': args['query'], 'page_size': args['page_size'], 'filter': {'value': 'page', 'property': 'object'}}
            if args['cursor']:
                payload['start_cursor'] = args['cursor']
            check()
            data = await self.request("POST", "https://api.notion.com/v1/search", headers=headers, json=payload)
            check()
            return paged(data, args, scope='page titles', has_more=data.get('has_more'), cursor=data.get('next_cursor'))
        url = f"https://api.notion.com/v1/blocks/{args['page_id']}/children"
        if name == "notion_page":
            params = {'page_size': args['page_size']}
            if args['cursor']:
                params['start_cursor'] = args['cursor']
            check()
            data = await self.request("GET", url, headers=headers, params=params)
            check()
            return {**paged(data, args, scope='direct block children', has_more=data.get('has_more'), cursor=data.get('next_cursor')),
                    'child_collections': [{'page_id': block['id']} for block in data.get('results', []) if block.get('has_children')]}
        # Notion's API limits each rich-text value to 2,000 characters, arrays
        # to 100 blocks, and payloads to 500 KB. These are transport boundaries;
        # the full requested text remains represented across acknowledged parts.
        results, rich_text, completed = [], [], 0
        async def append_batch(batch):
            check()
            return await self.request('PATCH', url, headers=headers, json={'children': batch})
        batches = []
        for offset in range(0, len(args['text']), 2000):
            chunk = {'type': 'text', 'text': {'content': args['text'][offset:offset+2000]}}
            block = {'object': 'block', 'type': 'paragraph', 'paragraph': {'rich_text': [*rich_text, chunk]}}
            if rich_text and (len(rich_text) == 100 or len(json.dumps({'children': [block]}, ensure_ascii=False).encode()) > 500000):
                batches.append(rich_text)
                rich_text = []
            rich_text.append(chunk)
        if rich_text:
            batches.append(rich_text)
        for rich_text in batches:
            children = [{'object': 'block', 'type': 'paragraph', 'paragraph': {'rich_text': rich_text}}]
            try:
                result = await append_batch(children)
            except ConnectorError as exc:
                return {**exc.receipt(write=True), 'acknowledged_results': results, 'completed_characters': completed,
                        'instruction': 'Earlier parts are acknowledged. Verify the failed part at the destination before continuing; do not append the entire original text again.'}
            results.extend(result.get('results', []))
            completed += sum(len(item['text']['content']) for item in rich_text)
        return {**result, 'results': results, 'completed_characters': completed, 'complete': True}

    def slack_sender_name(self, run):
        # Only the broker supplies run context. Never accept a sender from tool
        # arguments or fall back to the connection owner in a shared chat.
        actor = (run or {}).get('active_user_id')
        if not actor and run and not run.get('chat_enabled'):
            actor = run.get('owner_id')
        rows = self.store.rows('SELECT name,email,kind FROM users WHERE id=?', (actor,)) if actor else []
        if not rows or rows[0]['kind'] not in {'google', 'cloudflare', 'oidc', 'slack'}:
            raise ConnectorError('Slack sends require an identified requester. Sign in with Google or send from your Slack account.', dispatched=False)
        label = ' '.join((rows[0]['name'] or rows[0]['email']).split())
        if not label:
            raise ConnectorError('The Slack requester has no profile name. Reconnect your sign-in before sending.', dispatched=False)
        return html.escape(label, quote=False)

    async def slack_send(self, args, run, *, instance_id, thread_ts=None, operation='slack_send', generation=None):
        if generation is None:
            generation = self._for_provider(instance_id, "slack")["generation"]

        def check():
            if operation != 'slack_send' and not self.allowed('slack_send', instance_id=instance_id):
                raise ConnectorError("This operation is disabled by your organization's connection policy.", dispatched=False)
            self.guard(operation, run, generation, instance_id=instance_id)

        check()
        text = f"{self.slack_sender_name(run)}: {args['text']}"
        installation = self.slack_installation(instance_id)
        identity = await self.slack_identities.requester(run, instance_id=instance_id) if args['channel'] == 'me' else None
        # Sending must not load or refresh the shared search user's credential.
        # Slack DMs belong to their participants: resolve the recipient as the bot.
        headers = {'Authorization': f'Bearer {await self.slack_bot_token(instance_id)}'}
        scopes = set(installation.get('scopes', []))
        channel = identity['user_id'] if identity else args['channel']
        if identity:
            self.slack_identities.check_requester(run, installation)
        if 'chat:write' not in scopes:
            raise ConnectorError('Reconnect Slack with the Taskonaut bot chat:write permission to send messages.', dispatched=False)
        check()
        if channel.startswith(('U', 'W')):
            if 'im:write' not in scopes:
                raise ConnectorError('Reconnect Slack with the Taskonaut bot im:write permission to open DMs.', dispatched=False)
            result = await self.request('POST', 'https://slack.com/api/conversations.open',
                                        headers=headers, json={'users': channel})
            channel = (result.get('channel') or {}).get('id')
            if not isinstance(channel, str) or not re.fullmatch(r'D[A-Z0-9]{7,30}', channel):
                raise ConnectorError('Slack did not return a bot DM conversation. No message was sent.', dispatched=False)
        if identity:
            self.slack_identities.check_requester(run, installation)
            if await self.slack_identities.requester(run, instance_id=instance_id) != identity:
                raise ConnectorError('Your Slack recipient changed. Resolve your identity again before sending.', dispatched=False)
            self.slack_identities.check_requester(run, installation)
        check()
        parts = []
        for offset in range(0, len(text), 40000):  # Slack's text field limit.
            part = text[offset:offset+40000]
            payload = {'channel': channel, 'text': part, 'metadata': slack_metadata(self, channel, part, instance_id=instance_id),
                       'unfurl_links': False, 'unfurl_media': False}
            if thread_ts or parts:
                payload['thread_ts'] = thread_ts or parts[0]['ts']
            try:
                check()
                if identity:
                    self.slack_identities.check_requester(run, installation)
                result = await self.request('POST', 'https://slack.com/api/chat.postMessage', headers=headers, json=payload)
                if not result.get('ts') or (thread_ts and (result.get('ok') is not True or result.get('channel') != channel)):
                    raise ConnectorError('Slack did not return the message receipt.', code='missing_receipt', dispatched=True)
            except ConnectorError as exc:
                return {**exc.receipt(write=True), 'acknowledged_messages': parts, 'completed_formatted_characters': offset,
                        'instruction': 'Earlier parts are acknowledged. Read the destination to verify the failed part before continuing; do not resend the full message.'}
            parts.append({'channel': result.get('channel', channel), 'ts': result['ts']})
        return {**result, 'channel': parts[0]['channel'], 'ts': parts[0]['ts'], 'parts': parts, 'complete': True}

    def authorization_url(self, provider, state):
        if provider not in OAUTH_PROVIDERS:
            raise ConnectorError("Use this provider's own enrollment flow.", dispatched=False)
        client_id = getattr(self.settings, f"{provider}_client_id")
        params = {"client_id": client_id, "redirect_uri": self.redirect_uri(provider), "state": state, "response_type": "code"}
        if provider == "glitchtip":
            resource = str(getattr(self.settings, "glitchtip_mcp_url", "")).rstrip("/")
            parsed = urlsplit(resource)
            if (not resource.endswith("/mcp") or parsed.scheme != "https" or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment):
                raise ConnectorError("Configure the exact GlitchTip HTTPS MCP resource.", code="invalid_configuration",
                                     dispatched=False)
            params.update(scope=GLITCHTIP_SCOPE, code_challenge=pkce_challenge(
                pkce_verifier(self.security.secret, state)), code_challenge_method="S256", resource=resource)
            base = resource.removesuffix("/mcp") + "/mcp/authorize"
            return base + "?" + urlencode(params)
        if provider == "linear":
            params.update(scope="read,write", actor="user")
            base = "https://linear.app/oauth/authorize"
        elif provider == "slack":
            params.update(user_scope="search:read,channels:history,groups:history,im:history,mpim:history")
            if self.settings.slack_bot_enabled:
                params["scope"] = "app_mentions:read,chat:write,chat:write.customize,im:write,im:history,reactions:read,reactions:write,assistant:write,files:write,files:read"
                if self.settings.slack_identity_linking_enabled:
                    params["scope"] += ",users:read,users:read.email"
                if self.settings.slack_thread_chat_enabled:
                    params["scope"] += ",channels:history,groups:history,channels:read,groups:read"
            base = "https://slack.com/oauth/v2/authorize"
        else:
            params["owner"] = "user"
            base = "https://api.notion.com/v1/oauth/authorize"
        return base + "?" + urlencode(params)

    def redirect_uri(self, provider):
        return f"{self.settings.public_url.rstrip('/')}/oauth/{provider}/callback"

    async def exchange(self, provider, *, code=None, refresh_token=None, state=None, base_url=None):
        if provider not in OAUTH_PROVIDERS:
            raise ConnectorError("Use this provider's own enrollment flow.", dispatched=False)
        if provider == "glitchtip":
            return await self._exchange_glitchtip(
                code=code, refresh_token=refresh_token, state=state, base_url=base_url,
            )
        client_id = getattr(self.settings, f"{provider}_client_id")
        client_secret = getattr(self.settings, f"{provider}_client_secret")
        payload = {"grant_type": "refresh_token" if refresh_token else "authorization_code"}
        if refresh_token:
            payload["refresh_token"] = refresh_token
        else:
            payload.update(code=code, redirect_uri=self.redirect_uri(provider))
        if provider == "notion":
            result = await self.request("POST", "https://api.notion.com/v1/oauth/token", auth=(client_id, client_secret), json=payload)
        else:
            payload.update(client_id=client_id, client_secret=client_secret)
            result = await self.request("POST", "https://api.linear.app/oauth/token" if provider == "linear" else "https://slack.com/api/oauth.v2.access", data=payload)
        if provider == "slack" and result.get("authed_user") and (
            not refresh_token or result["authed_user"].get("access_token")
        ):
            # Preserve the workspace bot independently from the user token used
            # by Slack search. User-token refresh must not erase the bot grant.
            user = result["authed_user"]
            if result.get("access_token"):
                user["bot"] = {key: result[key] for key in (
                    "access_token", "refresh_token", "expires_in", "bot_user_id",
                    "app_id", "bot_id", "team", "scope", "is_enterprise_install",
                ) if key in result}
                if user["bot"].get("expires_in"):
                    user["bot"]["expires_at"] = time.time() + user["bot"]["expires_in"]
            result = user
        if provider == "slack" and not refresh_token and result.get("token_type") == "bot":
            raise ConnectorError("Slack did not return a user grant. Reconnect with the required user scopes.",
                                 dispatched=False)
        if not result.get("access_token"):
            raise ConnectorError("The app did not return an access token. Reconnect with the required user scopes.", dispatched=False)
        result["kind"] = "oauth"
        if result.get("expires_in"):
            result["expires_at"] = time.time() + result["expires_in"]
        return result

    async def _exchange_glitchtip(self, *, code=None, refresh_token=None, state=None, base_url=None):
        """Public native-client token exchange; PKCE only, no client secret or DCR."""
        resource = str(base_url or getattr(self.settings, "glitchtip_mcp_url", "")).rstrip("/")
        parsed = urlsplit(resource)
        if (not resource.endswith("/mcp") or parsed.scheme != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ConnectorError("Configure the exact GlitchTip HTTPS MCP resource.", code="invalid_configuration",
                                 dispatched=False)
        payload = {"client_id": self.settings.glitchtip_client_id, "resource": resource}
        if refresh_token:
            payload.update(grant_type="refresh_token", refresh_token=refresh_token)
        else:
            if not code or not state:
                raise ConnectorError("Start the GlitchTip authorization again.", code="invalid_configuration",
                                     dispatched=False)
            payload.update(grant_type="authorization_code", code=code,
                           code_verifier=pkce_verifier(self.security.secret, state),
                           redirect_uri=self.redirect_uri("glitchtip"))
        result = await self.request("POST", resource.removesuffix("/mcp") + "/mcp/token", data=payload)
        if (result.get("token_type") != "Bearer" or not result.get("access_token")
                or (result.get("scope") not in (None, GLITCHTIP_SCOPE))
                or type(result.get("expires_in")) is not int or result["expires_in"] <= 0):
            raise ConnectorError("GlitchTip did not return the read-only OAuth grant.", code="provider_rejected",
                                 dispatched=True)
        return {"base_url": resource, "token": result["access_token"],
                "refresh_token": result.get("refresh_token"), "expires_at": time.time() + result["expires_in"],
                "kind": "oauth"}
