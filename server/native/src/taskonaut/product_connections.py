"""Live canonical account grants and onboarding for the native core.

Runtime owns construction: ``ProductConnections(runtime.product, runtime.database)``.
Database.resolve_grants delegates here in product mode. Grants contain references,
never tokens; calls re-resolve credentials and authority on the trusted worker.
The source Connectors service has no dependency on an old execution engine.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from functools import wraps
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakValueDictionary

from app.connectors import (
    ACCOUNT_SCOPED_ADAPTERS,
    INFRASTRUCTURE_PROVIDERS,
    PROVIDERS,
    READ_SERVICES,
    Provider,
)
from app.db import database as source_database
from app.infrastructure_connections import MAX_KUBERNETES_NAMESPACES
from app.mcp_tools import MCP_NAMES, MCP_OPERATIONS, MCPToolArgs
from app.piping_mcp import piping_mcp_connection
from app.planfix import PlanfixConnection, planfix_connection
from app.project_connections import ProjectConnection, SonarQubeConnection
from app.toolbox import published
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_ai import RunContext, Tool
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.toolsets.abstract import ToolsetTool

from .connection_catalog import CatalogToolset, ConnectionCatalog
from .connection_policy import ConnectionPolicy
from .contracts import Grant, RunScope
from .product_connector_execution import CanonicalConnectorExecution

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database
    from .product_resources import ProductResources
    from .source_captures import SourceCaptures


PIPING_INVENTORY_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
logger = logging.getLogger(__name__)


def historical_piping_base_url(credentials: Any) -> str | None:
    """Validate the retired Piping inventory credential shape and normalize its endpoint.

    Only local parsing runs: no provider client, catalog entry or enrollment.
    The exact normalized endpoint feeds the historical grant preimage below.
    """
    from app.connection_authority import AUTHORITY

    if (not isinstance(credentials, dict) or credentials.get("enabled") is False
            or set(credentials) - {"base_url", "token", "account_scope",
                                   "verification_device_id", "kind", AUTHORITY}):
        return None
    base, token, scope = (credentials.get(name) for name in ("base_url", "token", "account_scope"))
    verification = credentials.get("verification_device_id")
    if ("device_id" in credentials or "device_ids" in credentials
            or scope != "full" or credentials.get("kind", "personal") != "personal"
            or not isinstance(base, str) or base != base.strip()
            or not isinstance(token, str) or not token or token != token.strip()
            or len(token) > 4096 or token.lower() == "oauth"
            or any(ord(char) < 33 or ord(char) == 127 for char in token)
            or (verification is not None and (
                not isinstance(verification, str)
                or PIPING_INVENTORY_UUID.fullmatch(verification) is None))):
        return None
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        return None
    path = url.path.rstrip("/")
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or port == 0 or any(char in base for char in "?#%\\")
            or any(ord(char) <= 32 or ord(char) == 127 for char in base)
            or any(part in {".", ".."} for part in path.split("/")) or "//" in path
            or not path.endswith("/api/v1/mcp")):
        return None
    return urlunsplit((url.scheme, url.netloc.lower(), path, "", ""))


class ProductConnections:
    def __init__(self, product: ProductResources, database: Database):
        from app.connectors import Connectors
        from app.identities import SlackIdentities
        from app.requester_identity import same_requester

        self.product, self.database = product, database
        self.store, self.security, self.settings = product.store_proxy, product.security, product.settings
        self.connectors = Connectors(cast(Any, self.store), self.security, self.settings)
        self.github_mcp_url: str | None = None
        self.identities = SlackIdentities(
            self.store, self.connectors, self.settings, self.security, CommittedSourceWrites(),
            lambda owner, actor: same_requester(self.store, owner, actor),
        )
        cast(Any, self.connectors).slack_identities = self.identities
        self.execution = CanonicalConnectorExecution(self)
        self.source_captures: SourceCaptures | None = None
        # A pinned ref cannot change during one run. Echo a successful read
        # instead of asking the provider again when a model repeats the exact
        # call; the earlier result stays in the conversation.
        self._read_echoes: set[tuple[str, str]] = set()
        self._credential_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._public_repositories: dict[int, tuple[float, dict[str, Any]]] = {}
        self._public_repository_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    async def saved_source_credentials(self, grant: Grant) -> dict[str, Any]:
        """Read local source material; historical reads must not refresh an expired token."""
        from app.connection_authority import connection_row

        from .source_captures import source_owners

        if grant.kind not in source_owners() or grant.policy.get("product", {}).get("personal_owner"):
            raise PermissionError("The selected account is not a retained source.")
        instance_id = await self.instance_id_for_grant(grant)
        row = await source_database(connection_row, self.store, instance_id)
        if (row["provider"] != grant.kind or row["encrypted"] is None
                or await self.instance_id_for_grant(grant) != instance_id):
            raise PermissionError("The retained source connection changed.")
        return json.loads(self.security.decrypt(row["encrypted"]))

    def _historical_piping_grants(
        self, expected_policy: dict[str, Any] | None = None,
    ) -> list[tuple[Grant, dict[str, Any]]]:
        """Rebuild the retired Piping inventory preimage from unchanged local state.

        The old adapter exposed one account-wide, read-only inventory grant whose
        identity covered the endpoint, credential epoch, policy and audit
        revision. This is a read-only reconstruction: no provider client, no
        catalog entry and no enrollment. Only candidate instances whose policy
        could match are decrypted.
        """
        from app.connection_authority import POLICY_AUDIT_REVISIONS_QUERY, authority
        from app.connector_errors import ConnectorError

        revisions = {
            row["instance_id"]: row["revision"]
            for row in self.store.rows(POLICY_AUDIT_REVISIONS_QUERY)
        }
        expected_excluded = (
            None if expected_policy is None else list(expected_policy.get("excluded_tools", []))
        )
        found: list[tuple[Grant, dict[str, Any]]] = []
        for row in self.store.rows("SELECT * FROM connections WHERE provider='piping'"):
            if row["encrypted"] is None:
                continue
            try:
                policy = self.connectors.policy(row["instance_id"])
            except ConnectorError:
                continue
            if not policy["enabled"] or (
                    expected_excluded is not None
                    and list(policy["excluded_tools"]) != expected_excluded):
                continue
            try:
                credentials = json.loads(self.security.decrypt(row["encrypted"]))
            except (TypeError, ValueError):
                continue
            base_url = historical_piping_base_url(credentials)
            if base_url is None:
                continue
            reference = {
                "provider": "piping", "personal_owner": None, "repository_id": None,
                "access": "organization", "policy_audit": revisions.get(row["instance_id"]),
                "epoch": authority(credentials, row["encrypted"]),
                # The retired adapter enforced read-only for every inventory grant.
                "read_only": True,
                "excluded_tools": list(policy["excluded_tools"]),
                "account_scope": "full", "base_url": base_url,
            }
            digest = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
            found.append((Grant(
                id=str(uuid5(NAMESPACE_URL, "taskonaut/canonical-connection/" + digest)),
                kind="piping", revision=int(digest[:7], 16) + 1, credential="",
                read_only=True,
                policy={"require_approval": False,
                        "excluded_tools": list(policy["excluded_tools"]),
                        "product": {"provider": "piping", "personal_owner": None,
                                    "access": "organization", "repository_id": None,
                                    "authority": digest, "account_scope": "full",
                                    "base_url": base_url}},
            ), credentials))
        return found

    async def historical_source_grant(
        self, grant_id: str, revision: int, policy: dict[str, Any],
    ) -> Grant | None:
        """Return only the unchanged pre-cutover Piping grant with this exact authority."""
        matches = [grant for grant, _ in await source_database(self._historical_piping_grants, policy)
                   if (grant.id, grant.revision, grant.policy) == (grant_id, revision, policy)]
        return matches[0] if len(matches) == 1 else None

    async def historical_source_credentials(self, grant: Grant) -> dict[str, Any]:
        """Decrypt only the saved credential belonging to the exact historical grant."""
        matches = [credentials for candidate, credentials in await source_database(
            self._historical_piping_grants, grant.policy,
        ) if candidate == grant]
        if len(matches) == 1:
            return matches[0]
        raise PermissionError("The retained source connection changed.")

    def _grant_pairs(
        self, actor_id: str, *, shared_session: bool, surface: str,
        source_store: Any = None, source_connectors: Any = None, selected_ids: Sequence[str] = (),
        sign_in_policy: Callable[[], Any] | None = None,
        read_only_catalog: bool = False, agent_catalog: bool = False,
    ) -> list[tuple[str, Grant]]:
        """One same-snapshot pass over actual named instances.

        Every instance of every type contributes its own grants. The hashed
        authority keeps the historical preimage exactly (provider, owner,
        access, scope, per-instance epoch and history revision, including a
        missing history as ``None``); the instance UUID travels beside the
        unmodified Grant and never enters a policy, a fingerprint or a receipt.
        Two instances that would produce the same authority fail closed instead
        of silently sharing or picking one.
        """
        from app.connection_authority import POLICY_AUDIT_REVISIONS_QUERY, authority
        from app.connector_errors import ConnectorError
        from app.glitchtip import glitchtip_connection
        from app.infrastructure_connections import CONNECTIONS, target_fingerprint
        from app.ironrag import ironrag_connection
        from app.project_connections import gitlab_connection, project_connection

        store = source_store if source_store is not None else self.store
        connectors = source_connectors if source_connectors is not None else self.connectors
        instances = sorted(store.rows("SELECT * FROM connections"), key=lambda row: row["instance_id"])
        revisions = {
            row["instance_id"]: row["revision"]
            for row in store.rows(POLICY_AUDIT_REVISIONS_QUERY)
        }
        personal = connectors.personal_slack
        # The snapshot path supplies the sign-in policy reader because the
        # admission transaction already owns the authority lock.
        owner = (personal.owner(actor_id, policy=sign_in_policy)
                 if surface != "slack" else None)
        personal_rows: list[dict[str, Any]] = personal.grants(owner) if owner else []
        personal_configured = any(row.get("encrypted") is not None for row in personal_rows)

        result: list[tuple[str, Grant]] = []
        identities: dict[str, str] = {}

        def emit(instance_id: str, provider: str, row: dict[str, Any], credentials: dict[str, Any],
                 grant_owner: str | None, access: str, policy: dict[str, Any], audit: int | None,
                 scopes: Sequence[int | str | None], *, account_config: Any = None,
                 project_config: Any = None, library_config: Any = None,
                 error_project_config: Any = None,
                 infrastructure: Any = None, target_fingerprints: dict[int | str, str] | None = None,
                  app_version: str | None = None, projection: bool = False) -> None:
            fingerprints = target_fingerprints or {}
            for scope_id in scopes:
                reference: dict[str, Any] = {
                    "provider": provider, "personal_owner": grant_owner,
                    "repository_id": scope_id if provider == "github" else None,
                    "access": access, "policy_audit": audit,
                    "epoch": authority(credentials, row["encrypted"]),
                    "read_only": bool(policy["read_only"] or grant_owner or provider == "glitchtip" or (
                        provider == "youtrack" and isinstance(account_config, ProjectConnection)
                        and not account_config.write) or (
                        provider == "planfix" and isinstance(project_config, PlanfixConnection)
                        and not project_config.write)),
                    "excluded_tools": list(policy["excluded_tools"]),
                }
                if provider == "github":
                    reference["app_version"] = app_version
                if account_config is not None:
                    reference["account_scope"] = "full"
                    reference["base_url"] = account_config.base_url
                if project_config is not None:
                    reference["project_id"] = scope_id
                    reference["base_url"] = project_config.base_url
                if library_config is not None:
                    reference["library_ref"] = scope_id
                    reference["base_url"] = library_config.base_url
                if error_project_config is not None:
                    reference["project_ref"] = scope_id
                    reference["base_url"] = error_project_config.base_url
                if infrastructure is not None:
                    reference[str(infrastructure.reference_key)] = scope_id
                    reference["target_sha256"] = fingerprints[str(scope_id)]
                if projection:
                    reference["projection"] = "gitlab-organization-read-only"
                    reference["read_only"] = True
                digest = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
                identity = str(uuid5(NAMESPACE_URL, "taskonaut/canonical-connection/" + digest))
                token_scope = provider == "ironrag" and account_config is not None
                if token_scope and not agent_catalog and identity not in selected_ids:
                    continue
                if projection and not read_only_catalog and identity not in selected_ids:
                    continue
                if instance_id:
                    previous = identities.setdefault(identity, instance_id)
                    if previous != instance_id:
                        raise PermissionError(
                            "Two connection instances share the same canonical authority. "
                            "Reconnect the duplicate with distinct credentials.",
                        )
                if surface == "slack" and access == "bot" and identity not in selected_ids:
                    continue
                result.append((instance_id, Grant(
                    id=identity, kind=provider, revision=int(digest[:7], 16) + 1,
                    credential="", read_only=reference["read_only"],
                    policy={"require_approval": False,
                            **({"allowed_tools": [MCP_OPERATIONS[provider]]} if token_scope else {}),
                            "excluded_tools": list(policy["excluded_tools"]),
                            "product": {
                        "provider": provider, "personal_owner": grant_owner, "access": access,
                         "repository_id": reference["repository_id"], "authority": digest,
                         **({"account_scope": "full", "base_url": account_config.base_url}
                            if account_config is not None else {}),
                         **({"project_id": scope_id, "base_url": project_config.base_url,
                              "write": project_config.write}
                           if project_config is not None else {}),
                          **({"claim": True, "write": True} if provider == "youtrack"
                            and identity == self.database.settings.youtrack_claim_grant
                            and not reference["read_only"] and (project_config or account_config).write else {}),
                         **({"library_ref": scope_id, "base_url": library_config.base_url}
                           if library_config is not None else {}),
                         **({"project_ref": scope_id, "base_url": error_project_config.base_url}
                           if error_project_config is not None else {}),
                         **({infrastructure.reference_key: scope_id,
                             "target_sha256": fingerprints[str(scope_id)]}
                           if infrastructure is not None else {}),
                    }},
                )))

        for row in instances:
            provider, instance_id = row["provider"], row["instance_id"]
            # A draft or disconnected row is an actual named instance but holds
            # no authority. Unknown providers are skipped, never guessed.
            if provider not in PROVIDERS or row["encrypted"] is None:
                continue
            try:
                policy = connectors.policy(instance_id)
            except ConnectorError:
                continue
            if not policy["enabled"]:
                continue
            try:
                credentials = json.loads(self.security.decrypt(row["encrypted"]))
            except (TypeError, ValueError):
                continue
            scopes: list[int | str | None] = [None]
            project_config = None
            infrastructure = None
            target_fingerprints: dict[int | str, str] = {}
            account_config = None
            library_config = None
            error_project_config = None
            app_version = None
            if provider == "github":
                try:
                    github = connectors.github.for_instance(instance_id)
                    scopes = github.connected_ids(credentials)
                    app_version = github.connection_version()
                except (ConnectorError, ValueError):
                    # Never do provider I/O under an admission transaction and
                    # never break unrelated accounts.
                    continue
            elif provider == "gitlab":
                try:
                    account_config = gitlab_connection(credentials)
                except ConnectorError:
                    # Saved finite project consent must never become account consent.
                    continue
            elif provider == "toolbox":
                try:
                    published(credentials)
                except ConnectorError:
                    continue
            elif provider == "piping":
                try:
                    piping_mcp_connection(credentials)
                except ConnectorError:
                    # An inventory-only enrollment cannot become an MCP grant.
                    continue
            elif provider in ACCOUNT_SCOPED_ADAPTERS:
                try:
                    account_config = ACCOUNT_SCOPED_ADAPTERS[provider](credentials)
                except ConnectorError:
                    continue
            elif provider == "youtrack":
                try:
                    project_config = project_connection(provider, credentials)
                except ConnectorError:
                    continue
                if project_config.all_projects:
                    account_config, project_config = project_config, None
                else:
                    scopes = list(project_config.project_ids)
            elif provider == "ironrag":
                try:
                    library_config = ironrag_connection(credentials)
                except ConnectorError:
                    continue
                scopes = list(library_config.library_refs)
            elif provider == "glitchtip":
                try:
                    error_project_config = glitchtip_connection(credentials)
                except ConnectorError:
                    continue
                scopes = list(error_project_config.project_refs)
            elif provider == "planfix":
                try:
                    project_config = planfix_connection(credentials)
                except ConnectorError:
                    continue
                scopes = list(project_config.project_numbers)
            elif provider in INFRASTRUCTURE_PROVIDERS:
                try:
                    infrastructure = CONNECTIONS[provider](credentials)
                    target_fingerprints = {
                        reference: target_fingerprint(infrastructure, reference)
                        for reference in infrastructure.references
                    }
                except ConnectorError:
                    continue
                scopes = list(infrastructure.references)
            if provider != "slack":
                emit(instance_id, provider, row, credentials, None, "organization", policy,
                     revisions.get(instance_id), scopes, account_config=account_config,
                     project_config=project_config, library_config=library_config,
                     error_project_config=error_project_config,
                     infrastructure=infrastructure, target_fingerprints=target_fingerprints,
                     app_version=app_version)
                if provider == "gitlab" and not policy["read_only"]:
                    emit(instance_id, provider, row, credentials, None, "organization", policy,
                         revisions.get(instance_id), scopes, account_config=account_config,
                         projection=True)
                if library_config is not None and (agent_catalog or selected_ids):
                    # The token-wide MCP grant must never reuse a library grant.
                    emit(instance_id, provider, row, credentials, None, "organization", policy,
                         revisions.get(instance_id), [None], account_config=library_config)
                continue
            bot = credentials.get("bot") if isinstance(credentials.get("bot"), dict) else {}
            installed = bool(bot.get("access_token"))
            if personal_configured:
                # A private credential hides the organization search account on
                # every non-Slack surface but is never selected from a shared run.
                if installed:
                    emit(instance_id, provider, row, credentials, None, "bot", policy,
                         revisions.get(instance_id), scopes)
                continue
            emit(instance_id, provider, row, credentials, None, "organization", policy,
                 revisions.get(instance_id), scopes)
            if installed:
                emit(instance_id, provider, row, credentials, None, "bot", policy,
                     revisions.get(instance_id), scopes)

        if (personal_rows and owner and not shared_session and surface == "web" and owner == actor_id):
            # The private rows are their own instances with their own persisted
            # policy audit, excluded tools and epoch. They are never inferred
            # from an organization row or team, and a shared run never receives
            # one; only the original owner in a private web context may select.
            for personal_row in personal_rows:
                if personal_row.get("encrypted") is None:
                    continue
                instance_id = personal_row["instance_id"]
                policy = personal.policy(owner, instance_id)
                if not policy or not policy["enabled"]:
                    continue
                try:
                    credentials = json.loads(self.security.decrypt(personal_row["encrypted"]))
                    excluded = json.loads(personal_row.get("excluded_tools") or "[]")
                except (TypeError, ValueError):
                    continue
                if not isinstance(excluded, list) or any(
                        not isinstance(name, str) or not name for name in excluded):
                    continue
                emit(instance_id, "slack", personal_row, credentials, owner, "personal_reads",
                     {"enabled": True, "read_only": True,
                      "excluded_tools": list(dict.fromkeys(excluded))},
                     personal_row.get("policy_audit"), [None])
        return result

    async def resolve_grants(
        self, actor_id: str, selections: list[str], *,
        shared_session: bool = False, surface: str = "web", db: AsyncSession | None = None,
    ) -> list[Grant]:
        """Resolve only exact grant IDs; a provider type is never an account."""
        if not selections:
            return []
        if db is not None:
            def snapshot(session):
                source, connectors = self._connection_snapshot(session)
                return self._grant_pairs(
                    actor_id, shared_session=shared_session, surface=surface,
                    source_store=source, source_connectors=connectors, selected_ids=selections,
                    sign_in_policy=source.authentication_policy,
                )

            # run_sync adapts the canonical pure helpers to async SQL on this
            # exact connection; it never checks out a source Store pool slot.
            available = await db.run_sync(snapshot)
        else:
            available = await source_database(
                self._grant_pairs, actor_id, shared_session=shared_session, surface=surface,
                selected_ids=selections,
            )
        selected: dict[str, Grant] = {}
        for selection in dict.fromkeys(selections):
            matches = [(instance_id, grant) for instance_id, grant in available if grant.id == selection]
            if not matches:
                raise HTTPException(
                    403, "A selected product account changed or is unavailable on this surface. "
                    "Refresh Connections and select the current account.",
                )
            if len(matches) != 1:
                raise HTTPException(403, "A selected product account is ambiguous across instances.")
            instance_id, grant = matches[0]
            if not instance_id:
                raise HTTPException(403, "A selected product account is not bound to an instance.")
            selected[grant.id] = grant
        return sorted(selected.values(), key=lambda item: item.id)

    def _connection_snapshot(self, session: Any) -> tuple[Any, Any]:
        from types import SimpleNamespace

        from app.connectors import Connectors
        from app.requester_identity import same_requester

        from .product_connection_store import ConnectionSnapshot

        source = ConnectionSnapshot(session, self.product.identity.schema, reuse_connection_rows=True)
        connectors: Any = Connectors(cast(Any, source), self.security, self.settings)
        connectors.slack_identities = SimpleNamespace(
            same_requester=lambda owner, actor: same_requester(source, owner, actor),
        )
        return source, connectors

    async def selected_catalog(
        self, actor_id: str, selections: Sequence[str], *,
        shared_session: bool, surface: str, db: AsyncSession,
    ) -> list[dict[str, Any]]:
        """Describe only selected current grants on the caller's transaction."""
        if not selections:
            return []

        def snapshot(session):
            source, connectors = self._connection_snapshot(session)
            pairs = self._grant_pairs(
                actor_id, shared_session=shared_session, surface=surface,
                source_store=source, source_connectors=connectors, selected_ids=selections,
                sign_in_policy=source.authentication_policy,
            )
            wanted = set(selections)
            pairs = [(instance_id, grant) for instance_id, grant in pairs if grant.id in wanted]
            counts: dict[str, int] = {}
            for instance_id, grant in pairs:
                counts[grant.id] = counts.get(grant.id, 0) + 1
            rows = {row["instance_id"]: row for row in source.rows("SELECT * FROM connections")}
            result = []
            for instance_id, grant in pairs:
                if not instance_id or counts[grant.id] != 1:
                    continue
                owner = grant.policy["product"]["personal_owner"]
                if owner:
                    personal = connectors.personal_slack.grant(owner, instance_id)
                    account = personal
                else:
                    account = rows.get(instance_id)
                if not account:
                    continue
                account = dict(account)
                if grant.kind == "github":
                    github = connectors.github.for_instance(instance_id)
                    account["repositories"] = github.repository_options()
                name = self._catalog_name(grant, account)
                result.append({"id": grant.id, "instance_id": instance_id, "name": name,
                               "kind": grant.kind, "read_only": grant.read_only, "policy": grant.policy})
            return result

        return await db.run_sync(snapshot)

    def _grant_binding(self, grant: Grant | str, *, source_store: Any = None,
                       source_connectors: Any = None, sign_in_policy: Callable[[], Any] | None = None) -> str:
        """Use current authority, even when the caller has previously used this grant."""
        actor, shared_session, binding_surface = "", True, "automation"
        if isinstance(grant, Grant):
            reference = grant.policy.get("product") if isinstance(grant.policy, dict) else None
            personal_owner = reference.get("personal_owner") if isinstance(reference, dict) else None
            if personal_owner:
                actor, shared_session, binding_surface = personal_owner, False, "web"
            wanted = grant.id
        else:
            wanted = grant
        if not isinstance(wanted, str) or not wanted:
            raise PermissionError("A canonical connection grant is required.")
        candidates = self._grant_pairs(
            actor, shared_session=shared_session, surface=binding_surface,
            source_store=source_store, source_connectors=source_connectors,
            sign_in_policy=sign_in_policy, selected_ids=[wanted],
        )
        matches = [
            (instance_id, item) for instance_id, item in candidates
            if instance_id and item.id == wanted
            and (not isinstance(grant, Grant) or item == grant)
        ]
        if len(matches) != 1:
            raise PermissionError("The selected connection has no unique current instance.")
        return matches[0][0]

    async def instance_id_for_grant(self, grant: Grant | str, *, db: AsyncSession | None = None) -> str:
        """The trusted exact instance UUID behind an authorized grant."""
        if db is None:
            return await source_database(self._grant_binding, grant)
        from app.connectors import Connectors

        from .product_connection_store import ConnectionSnapshot

        def snapshot(session):
            source = ConnectionSnapshot(session, self.product.identity.schema, reuse_connection_rows=True)
            connectors = Connectors(cast(Any, source), self.security, self.settings)
            return self._grant_binding(grant, source_store=source, source_connectors=connectors,
                                       sign_in_policy=source.authentication_policy)

        return await db.run_sync(snapshot)

    async def slack_installation_for_grant(
        self, grant: Grant | str, *, db: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Only the safe team identity and authority of the selected installation.

        The team and installation authority are returned to the caller but are
        never written into a persisted grant policy.
        """
        from .product_slack_installation import installation

        if isinstance(grant, Grant) and grant.kind != "slack":
            raise PermissionError("This grant does not select the organization Slack account.")
        instance_id = await self.instance_id_for_grant(grant, db=db)
        if db is None:
            installed = await source_database(
                installation, self.store, self.connectors, self.security, instance_id,
            )
        else:
            from .product_slack_installation import snapshot as installation_snapshot

            installed = await installation_snapshot(
                db, self.product.identity.schema, self.security, self.settings, instance_id,
            )
        team = installed.get("team_id") if isinstance(installed, dict) else None
        authority = installed.get("authority") if isinstance(installed, dict) else None
        if not isinstance(team, str) or not team or not isinstance(authority, str) or not authority:
            raise HTTPException(409, "This Slack account has no current organization installation.")
        return {"team_id": team, "authority": authority}

    async def require_scope(self, scope: RunScope) -> None:
        current = await self.resolve_grants(
            scope.actor_id, [g.id for g in scope.grants],
            shared_session=scope.authority.visibility == "shared", surface=scope.authority.surface,
        )
        self.check_grants(scope, current)

    @staticmethod
    def require_grant(scope: RunScope, grant: Grant) -> None:
        if grant not in scope.grants or not grant.policy.get("product"):
            raise PermissionError("This product account was not selected.")

    @staticmethod
    def check_grants(scope: RunScope, current: list[Grant]) -> None:
        if current != sorted(scope.grants, key=lambda item: item.id):
            raise PermissionError("The selected product account authority changed.")

    async def check(self, scope: RunScope, grant: Grant) -> None:
        self.require_grant(scope, grant)
        # Native authorization already resolves live canonical grants under the
        # persisted execution context. Compare full policy against that same
        # snapshot instead of opening another source connection to read it again.
        current = await self.database.authorize_scope(scope)
        self.check_grants(scope, current)

    async def credentials(self, scope: RunScope, grant: Grant, *, write: bool = False) -> dict[str, Any]:
        return await self.credentials_for_grant(grant, authorize=lambda: self.check(scope, grant), write=write)

    async def credentials_for_grant(
        self, grant: Grant, *, authorize: Callable[[], Awaitable[None]], write: bool = False,
    ) -> dict[str, Any]:
        await authorize()
        if write and grant.read_only:
            raise PermissionError("This product account is read only.")
        instance_id = await self.instance_id_for_grant(grant)
        if grant.kind == "github":
            # Installation tokens are independently minted/cached per repository.
            # Retain single-flight for the same instance and repository without
            # serializing every selected repository behind one provider lock.
            reference = grant.policy["product"]
            key = f"github:{instance_id}:{reference['repository_id']}"
        else:
            key = instance_id
        lock = self._credential_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await authorize()
            value = await self._load_credentials(grant, write=write, instance_id=instance_id, authorize=authorize)
        await authorize()
        return value

    async def mcp_tool_names(
        self, grant: Grant, *, authorize: Callable[[], Awaitable[None]],
    ) -> list[str]:
        """List names using this instance's authenticated MCP transport."""
        if grant.kind not in MCP_OPERATIONS:
            raise PermissionError("Select an MCP connection.")
        credentials = await self.credentials_for_grant(grant, authorize=authorize)
        adapter = getattr(self.connectors, grant.kind)
        return await adapter.tool_names(credentials, before_send=authorize)

    async def _load_credentials(
        self, grant: Grant, *, write: bool, instance_id: str, authorize: Callable[[], Awaitable[None]],
    ) -> dict[str, Any]:
        reference = grant.policy["product"]
        if reference.get("access") == "bot":
            value: dict[str, Any] = {"access_token": await self.execution.call(
                lambda connectors: connectors.slack_bot_token(instance_id),
                authorize=authorize,
            )}
        elif reference["personal_owner"]:
            value, _ = await self.execution.call(
                lambda connectors: connectors.personal_slack.credentials(
                    reference["personal_owner"], instance_id,
                ),
                authorize=authorize,
            )
        elif grant.kind == "github":
            async def installation_token(connectors: Any) -> str:
                facade = connectors.github.for_instance(instance_id)
                return await facade.installation_token(
                    credentials=facade.saved_credentials(),
                    repository=reference["repository_id"], write=write,
                )
            token = await self.execution.call(installation_token, authorize=authorize)
            value = {"access_token": token}
        else:
            value = await self.execution.call(
                lambda connectors: connectors.credentials(instance_id), authorize=authorize,
            )
        if grant.kind == "gitlab":
            from app.project_connections import gitlab_connection

            account = gitlab_connection(value)
            if (account.base_url != reference.get("base_url") or reference.get("account_scope") != "full"
                    or "project_id" in reference):
                raise PermissionError("The selected GitLab account changed. Reconnect with account-wide consent.")
            value = {**value, "base_url": account.base_url, "account_scope": "full"}
        if grant.kind in ACCOUNT_SCOPED_ADAPTERS:
            account = ACCOUNT_SCOPED_ADAPTERS[grant.kind](value)
            if account.base_url != reference.get("base_url") or reference.get("account_scope") != "full":
                raise PermissionError("The selected account changed. Select the connection again.")
            if grant.kind in READ_SERVICES and not grant.read_only:
                raise PermissionError("This service connection only supports reads.")
            if grant.kind == "sonarqube" and not grant.read_only and not account.write:
                raise PermissionError("The SonarQube write consent changed. Reconnect the account.")
            value = {**value, "base_url": account.base_url, "account_scope": "full"}
            if grant.kind == "sonarqube":
                value["write"] = account.write
        if grant.kind == "youtrack":
            from app.project_connections import project_connection

            config = project_connection(grant.kind, value)
            if config.base_url != reference.get("base_url"):
                raise PermissionError("The selected project connection changed.")
            if config.all_projects:
                if (reference.get("account_scope") != "full" or "project_id" in reference
                        or (not grant.read_only and not config.write)):
                    raise PermissionError("The selected YouTrack account scope changed.")
                value = {**value, "base_url": config.base_url, "account_scope": "full",
                         **({"write": True} if config.write else {})}
            elif reference.get("project_id") in config.project_ids:
                value = {**value, "base_url": config.base_url, "project_ids": [reference["project_id"]]}
            else:
                raise PermissionError("The selected project connection changed.")
        if grant.kind == "ironrag":
            from app.ironrag import ironrag_connection

            library_config = ironrag_connection(value)
            if library_config.base_url != reference["base_url"]:
                raise PermissionError("The selected library connection changed.")
            if reference.get("account_scope") != "full":
                selected = library_config.narrowed([reference["library_ref"]])
                value = {**value, "base_url": selected.base_url, "library_refs": list(selected.library_refs)}
        if grant.kind == "glitchtip":
            from app.glitchtip import glitchtip_connection

            error_config = glitchtip_connection(value)
            if error_config.base_url != reference["base_url"]:
                raise PermissionError("The selected GlitchTip connection changed.")
            selected = error_config.narrowed([reference["project_ref"]])
            value = {**value, "base_url": selected.base_url, "project_refs": list(selected.project_refs)}
        if grant.kind == "planfix":
            planfix_config = planfix_connection(value)
            if (planfix_config.base_url != reference.get("base_url")
                    or planfix_config.write is not reference.get("write")):
                raise PermissionError("The selected Planfix connection changed.")
            project = reference.get("project_id")
            if project not in planfix_config.project_numbers:
                raise PermissionError("The selected Planfix project changed.")
            value = {**value, "base_url": planfix_config.base_url,
                     "project_numbers": [project]}
        if grant.kind in INFRASTRUCTURE_PROVIDERS:
            from app.connector_errors import ConnectorError
            from app.infrastructure_connections import CONNECTIONS, target_fingerprint

            connection = CONNECTIONS[grant.kind](value)
            selected_reference = reference.get(connection.reference_key)
            if not isinstance(selected_reference, str):
                raise PermissionError("This infrastructure account selected no exact target.")
            try:
                narrowed = connection.narrowed(selected_reference)
                fingerprint = target_fingerprint(narrowed, selected_reference)
            except ConnectorError:
                raise PermissionError("The selected infrastructure target changed. Reconnect the account.") from None
            if fingerprint != reference.get("target_sha256"):
                raise PermissionError("The selected infrastructure target changed. Reconnect the account.")
            value = narrowed.as_credentials()
        return value

    async def bot_token(
        self, scope: RunScope, grant: Grant, *, authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        """Mint the selected installation's bot token under a live request guard.

        ``authorize`` revalidates the caller's exact destination (a DM binding)
        in addition to the scope, and it is passed to the guarded transport, so
        a revocation or a sibling handoff while the worker or the rotating
        refresh lock waits cannot mint a token.
        """
        reference = grant.policy.get("product") if grant.kind == "slack" else None
        if not isinstance(reference, dict) or reference.get("personal_owner"):
            raise PermissionError("Only the organization Slack installation owns a bot token.")

        async def current() -> None:
            await self.check(scope, grant)
            if authorize is not None:
                await authorize()

        await current()
        instance_id = await self.instance_id_for_grant(grant)
        if not instance_id:
            raise PermissionError("The organization Slack installation is unavailable.")
        token = await self.execution.call(
            lambda connectors: connectors.slack_bot_token(instance_id), authorize=current,
        )
        await current()
        return token

    async def require_bot_dm(self, scope: RunScope, grant: Grant, channel: str) -> None:
        """A bot DM read needs this exact installation's persisted thread binding.

        The session, channel and requester alone are not authority: the same
        conversation must be bound to the selected grant's instance, workspace
        and installation authority, so a reconnect or a sibling installation
        cannot read a DM the selected bot never started.
        """
        if not channel.startswith("D"):
            return
        from app.connector_errors import ConnectorError
        from sqlalchemy import select

        from .models import SlackThread
        from .product_slack_installation import SlackInstallationUnavailable, installation
        from .product_slack_models import ProductSlackBinding

        instance_id = await self.instance_id_for_grant(grant)
        async with self.database.sessions() as db:
            row = (await db.execute(select(SlackThread, ProductSlackBinding).join(
                ProductSlackBinding, ProductSlackBinding.session_id == SlackThread.session_id,
            ).where(SlackThread.session_id == scope.session_id))).first()
        thread, binding = row if row is not None else (None, None)
        try:
            installed = await source_database(
                installation, self.store, self.connectors, self.security, instance_id,
            )
        except (SlackInstallationUnavailable, ConnectorError):
            raise ToolFailed(
                "The Slack installation bound to this conversation is not current. "
                "Reconnect it before reading its DMs."
            ) from None
        if (thread is None or binding is None
                or thread.channel_id != channel or binding.channel_id != channel
                or thread.instance_id != instance_id
                or not binding.matches_thread(thread)
                or not binding.matches_installation(installed)):
            raise ToolFailed(
                "Bot DM reads are limited to this Slack conversation's bound installation and requester. "
                "Use personal Slack in a private web chat for other personal reads."
            )
        owner = binding.requester_id
        if owner is None or not (
            owner == scope.actor_id or await source_database(self.identities.same_requester, scope.actor_id, owner)
        ):
            raise ToolFailed(
                "Bot DM reads are limited to this Slack conversation's verified requester. "
                "Use personal Slack in a private web chat for other personal reads."
            )

    async def catalog(
        self, actor_id: str, *, shared_session: bool = False, surface: str = "web",
        read_only: bool = False, agent_catalog: bool = False,
    ) -> list[dict[str, Any]]:
        metadata = {row["id"]: row for row in await self.accounts()}
        personal_rows: dict[str, dict[str, Any]] = {}
        if not shared_session and surface == "web":
            personal = self.connectors.personal_slack
            owner = await source_database(personal.owner, actor_id)
            if owner:
                personal_rows = {
                    row["instance_id"]: row
                    for row in await source_database(personal.instances, owner)
                }
        pairs = await source_database(
            self._grant_pairs, actor_id, shared_session=shared_session, surface=surface,
            read_only_catalog=(read_only or agent_catalog) and surface == "web", agent_catalog=agent_catalog,
        )
        result = []
        for instance_id, grant in pairs:
            if read_only and not grant.read_only:
                continue
            ref = grant.policy["product"]
            accounts = personal_rows if ref["personal_owner"] else metadata
            account = accounts.get(instance_id)
            if account is None:
                continue
            name = self._catalog_name(grant, account)
            result.append({
                "id": grant.id, "instance_id": instance_id, "name": name, "kind": grant.kind,
                "owner_id": ref["personal_owner"] or "", "shared": not bool(ref["personal_owner"]),
                "read_only": grant.read_only, "enabled": True, "revision": grant.revision,
                "policy": grant.policy, "source": "product",
            })
        return result

    @staticmethod
    def _catalog_name(grant: Grant, account: dict[str, Any]) -> str:
        ref = grant.policy["product"]
        name = account["name"]
        if ref.get("project_id"):
            name = f"{name} · {ref['project_id']}"
        if ref.get("library_ref"):
            name = f"{name} · {ref['library_ref']}"
        if ref.get("project_ref"):
            name = f"{name} · {ref['project_ref']}"
        if grant.kind in INFRASTRUCTURE_PROVIDERS:
            from app.infrastructure_connections import REFERENCE_KEYS

            target = ref.get(REFERENCE_KEYS[grant.kind])
            if target:
                name = f"{name} · {target}"
        if ref["repository_id"]:
            repository_name = next((
                repository["full_name"] for repository in account.get("repositories", [])
                if repository["id"] == ref["repository_id"]
            ), f"Repository {ref['repository_id']}")
            name = f"{name} · {repository_name}"
        if ref.get("access") == "bot":
            name = f"{name} · bot"
        return name

    async def accounts(self) -> list[dict[str, Any]]:
        """Actual named instances only; never one placeholder per provider type."""
        return await source_database(self.connectors.list)

    async def github_repository_name(self, grant: Grant) -> str:
        instance_id = await self.instance_id_for_grant(grant)
        repository_id = grant.policy["product"]["repository_id"]

        def read() -> str:
            return self.connectors.github.for_instance(instance_id).repository_name(repository_id)

        return await source_database(read)

    def toolset(self, scope: RunScope, grant: Grant) -> AbstractToolset[RunScope]:
        if grant.kind == "github":
            return ProductGitHubToolset(self, scope, grant)
        return self._canonical_tools(scope, grant)

    async def prepare_repository(self, scope: RunScope, sandbox: Any, context: dict[str, Any]) -> dict[str, Any]:
        from .product_github_bootstrap import prepare_repository
        return await prepare_repository(self, scope, sandbox, context)

    async def repository_context(self, scope: RunScope, context: dict[str, Any]) -> dict[str, Any] | None:
        from .product_github_bootstrap import repository_context
        return await repository_context(self, scope, context)

    async def repository_receipt(self, db, *, session_id: str, workspace_id: str, workspace_scope: str, repo_url: str) -> dict[str, Any] | None:
        from .product_github_bootstrap import repository_receipt
        return await repository_receipt(
            self, db, session_id=session_id, workspace_id=workspace_id, workspace_scope=workspace_scope, repo_url=repo_url,
        )

    async def resolve_repository(
        self, grant, repository: str, repository_id: int | None, *,
        connection_ids: Sequence[str], require_selected: bool,
    ) -> dict[str, Any]:
        """Verify an automation's repository using only its saved selection."""
        from .product_github_bootstrap import selected_repository

        principal = await self.product.identity.require_current(grant)
        async def selected_grants() -> list[Grant]:
            return await self.resolve_grants(
                principal.id, list(connection_ids), shared_session=True, surface="automation",
            )

        admitted = await selected_grants()
        async def current_selection():
            await self.product.identity.require_current(grant)
            if await selected_grants() != admitted:
                raise HTTPException(409, "The selected connections changed during repository lookup.")

        if require_selected or any(item.kind == "github" for item in admitted):
            selection = await selected_repository(self, admitted, repository, repository_id)
            if selection is None:
                raise HTTPException(409, "Select a GitHub connection for this repository.")
            if not ConnectionPolicy.model_validate(selection.grant.policy).allows("github_repository"):
                raise HTTPException(403, "The selected GitHub connection does not permit this repository lookup.")
            async def resolve(bound):
                github = bound.github.for_instance(selection.instance)
                identity = await github.selected_target({}, repository=repository, repository_id=selection.target)
                return identity, github.repository_name(identity)
            target, name = await self.execution.call(resolve, authorize=current_selection)
            result = {"repository_id": target, "repository": name, "repo_url": "https://github.com/" + name,
                      "connection_id": selection.grant.id, "public": False}
        else:
            value = await self.public_repository(repository, repository_id, refresh=True, authorize=current_selection)
            result = {"repository_id": value["id"], "repository": value["full_name"],
                      "repo_url": "https://github.com/" + value["full_name"], "connection_id": None, "public": True}
        await current_selection()
        return result

    async def public_repository(
        self, repository: str = "", repository_id: int | None = None, *, refresh: bool = False,
        authorize: Callable[[], Awaitable[None]],
    ) -> dict[str, Any]:
        """Bound repeated anonymous metadata reads by immutable ID, never cache authority.

        New name resolution/admission and explicit refresh always revalidate.
        The cache contains only public metadata; failed refreshes evict it and
        never borrow an organization token or serve expired state.
        """
        await authorize()
        if repository_id is None:
            value = await self.execution.call(
                lambda bound: bound.github.public_repository(repository), authorize=authorize, recheck=True,
            )
            self._cache_public_repository(value)
            return copy.deepcopy(value)
        entry = self._public_repositories.get(repository_id)
        if not refresh and entry and time.monotonic() - entry[0] < 300:
            return copy.deepcopy(entry[1])
        lock = self._public_repository_locks.setdefault(repository_id, asyncio.Lock())
        async with lock:
            await authorize()
            entry = self._public_repositories.get(repository_id)
            if not refresh and entry and time.monotonic() - entry[0] < 300:
                return copy.deepcopy(entry[1])
            try:
                value = await self.execution.call(
                    lambda bound: bound.github.public_repository(repository, repository_id),
                    authorize=authorize, recheck=True,
                )
                if value.get("id") != repository_id:
                    raise HTTPException(403, "GitHub did not confirm the requested permanent repository ID.")
                self._cache_public_repository(value)
            except BaseException:
                self._public_repositories.pop(repository_id, None)
                raise
            return copy.deepcopy(value)

    def _cache_public_repository(self, value: dict[str, Any]) -> None:
        if type(value.get("id")) is not int or value["id"] <= 0 or value.get("private") is not False:
            raise HTTPException(403, "GitHub did not confirm a public repository.")
        self._public_repositories[value["id"]] = (time.monotonic(), copy.deepcopy(value))
        while len(self._public_repositories) > 64:
            oldest = min(self._public_repositories, key=lambda key: self._public_repositories[key][0])
            self._public_repositories.pop(oldest, None)

    def _canonical_tools(self, scope: RunScope, grant: Grant) -> AbstractToolset[RunScope]:
        """Use canonical REST operations for API keys as well as OAuth tokens.

        Hosted Notion/Slack MCP OAuth is not interchangeable with an existing
        integration token. Native FunctionToolset owns schema validation/execution;
        the canonical provider helpers own their fixed-origin REST protocol.
        """
        from app.connectors import TOOLS

        from .connections import SelectedConnection, admitted_catalog_operation

        policy = ConnectionPolicy.model_validate(grant.policy)
        connection = SelectedConnection(grant, policy)
        tools = []
        for operation_name in TOOLS:
            if operation_name in MCP_NAMES and (scope.graph is None or scope.authority_id is None):
                continue
            desc = admitted_catalog_operation(connection, operation_name)
            if desc is None:
                continue
            # Other Slack operations lack a native requester or bot binding.
            if desc.provider == "slack" and operation_name not in {"slack_search", "slack_channel", "slack_thread", "slack_me", "slack_send"}:
                continue

            if operation_name in MCP_NAMES:
                def build_model(tool_name: str):
                    async def invoke(
                        ctx: RunContext[RunScope], method: Literal["tools/list", "tools/call"],
                        cursor: str | None = None, name: str | None = None,
                        arguments: dict[str, Any] | None = None,
                    ) -> Any:
                        if ctx.deps != scope:
                            raise PermissionError("The registered connector scope changed.")
                        request = MCPToolArgs(
                            method=method, cursor=cursor, name=name, arguments=arguments,
                        )
                        try:
                            return await self.execution.tool(
                                ctx.deps, grant, tool_name, request.model_dump(exclude_none=True), ctx=ctx,
                            )
                        except Exception:
                            logger.exception("Connected tool invocation failed: %s", tool_name)
                            raise
                    return invoke

                tool = Tool.from_schema(
                    build_model(operation_name), name=operation_name.removeprefix(desc.provider + "_"),
                    description=desc.description, json_schema=desc.schema.model_json_schema(),
                    takes_ctx=True,
                )
            else:
                def build(tool_name: str):
                    async def invoke(ctx: RunContext[RunScope], **arguments: Any) -> Any:
                        if ctx.deps != scope:
                            raise PermissionError("The registered connector scope changed.")
                        if tool_name == "gitlab_repository_file":
                            echo = (scope.root_run_id, json.dumps(
                                arguments, sort_keys=True, separators=(",", ":"),
                            ))
                            if echo in self._read_echoes:
                                return (
                                    "This exact file was already read successfully in this run. "
                                    "Its content is unchanged and appears earlier in this conversation. "
                                    "Do not call gitlab_repository_file again; continue with the next "
                                    "approved step, which is gitlab_create_commit."
                                )
                            try:
                                result = await self.execution.tool(ctx.deps, grant, tool_name, arguments, ctx=ctx)
                            except Exception:
                                logger.exception("Connected tool invocation failed: %s", tool_name)
                                raise
                            if len(self._read_echoes) >= 256:
                                self._read_echoes.clear()
                            self._read_echoes.add(echo)
                            from app.gitlab import repository_file_text
                            return repository_file_text(result)
                        try:
                            result = await self.execution.tool(ctx.deps, grant, tool_name, arguments, ctx=ctx)
                        except Exception:
                            logger.exception("Connected tool invocation failed: %s", tool_name)
                            raise
                        return result
                    return invoke

                tool = Tool.from_schema(
                    build(operation_name), name=operation_name.removeprefix(desc.provider + "_"),
                    description=desc.description, json_schema=desc.schema.model_json_schema(),
                    takes_ctx=True,
                )
            tool.metadata = {
                "annotations": {"readOnlyHint": desc.effect == "read"},
                "taskonaut_connection": {
                    "operation": operation_name,
                    "grant_id": grant.id,
                    "effect": desc.effect,
                    "risk": desc.risk,
                    "approval": desc.approval,
                    "reconciliation": desc.reconciliation,
                    "schema_name": desc.schema.__name__,
                },
            }
            tools.append(tool)
        return FunctionToolset(tools, id=f"connection_{grant.id}", max_retries=0)


class CommittedSourceWrites:
    """Canonical PostgreSQL writes already commit before their helpers return."""

    async def flush(self) -> None:
        return None


class ProductCatalogToolset(CatalogToolset):
    """Reuse canonical definitions across turns, never a turn's execution state.

    Only Taskonaut's canonical adapters opt in. Their schemas depend on the selected
    grants (including read/write policy), not the turn ID: REST tools come from
    fixed schemas; GitHub reads come from the admitted account's MCP catalog;
    publication definitions are fixed even though their closures enforce the
    current turn's approval/effect receipts. Those closures are never cached.

    Keep session, actor, product identity, provenance and the complete grant
    snapshot in the key. Arbitrary provider/context-dependent toolsets continue
    to use CatalogToolset's full-turn key.
    """

    def __init__(
        self, catalog: ConnectionCatalog, ctx: RunContext[RunScope],
        factory: Callable[[str | None], AbstractToolset[RunScope]],
        *, reconstruct: Callable[[ToolDefinition], AbstractToolset[RunScope] | None] | None = None,
    ):
        super().__init__(catalog, ctx, factory, reconstruct=reconstruct)
        from app.connectors import TOOLS

        providers = {grant.kind for grant in ctx.deps.grants}
        descriptors = {name: spec.as_dict() for name, spec in TOOLS.items() if spec.provider in providers}
        self.key = hashlib.sha256(json.dumps({
            "scope": catalog.key(replace(ctx, deps=replace(ctx.deps, turn_id=""))),
            "descriptors": descriptors,
        }, sort_keys=True).encode()).hexdigest()

    async def get_tools(self, ctx: RunContext[RunScope]) -> dict[str, ToolsetTool[RunScope]]:
        from .runtime import current

        service = current().product_connections
        if service is None or not ctx.deps.grants or any(
            not grant.policy.get("product") for grant in ctx.deps.grants
        ):
            raise PermissionError("Canonical product connections are required for schema reuse.")
        try:
            tools = await super().get_tools(ctx)
            # A cache entry is not proof that this turn is still running or that
            # its requester/account is still authorized. Check the full current
            # scope at the release boundary, including on hits and after awaits.
            await service.check(ctx.deps, ctx.deps.grants[0])
            return tools
        except (PermissionError, HTTPException):
            self.catalog.discard(self.key)
            raise


class ProductGitHubToolset(AbstractToolset[RunScope]):
    """Scoped native reads plus canonical publication/approval operations."""

    def __init__(self, service: ProductConnections, scope: RunScope, grant: Grant):
        self.service, self.scope, self.grant = service, scope, grant
        from .product_github_publication import toolset
        self.publications = toolset(service, scope, grant)

    @property
    def id(self) -> str:
        return f"connection_{self.grant.id}"

    async def _native(self, *, write: bool = False):
        from pydantic_ai_harness.github import GitHub

        value = await self.service.credentials(self.scope, self.grant, write=write)
        github = GitHub[RunScope](
            id=self.id, auth=value["access_token"], read_only=self.grant.read_only,
            include_instructions=False,
        )
        if self.service.github_mcp_url is not None:
            github.url = self.service.github_mcp_url
        return github.get_toolset()

    async def get_tools(self, ctx: RunContext[RunScope]) -> dict[str, ToolsetTool[RunScope]]:
        from .connection_policy import PROHIBITED_TOOLS, read_only_tool

        repository = await self.service.github_repository_name(self.grant)
        native = await self._native()
        async with native:
            tools = await native.get_tools(ctx)
        # Unknown writes/global searches are never inherited from a catalog change.
        selected = {
            name: tool for name, tool in tools.items()
            if name not in PROHIBITED_TOOLS and read_only_tool(tool.tool_def)
            and ({"owner", "repo"} <= set(tool.tool_def.parameters_json_schema.get("properties", {}))
                 or name in {"search_code", "search_issues", "search_pull_requests"})
        }
        selected.update(await self.publications.get_tools(ctx))
        await self.service.check(self.scope, self.grant)
        return {
            name: replace(tool, toolset=self, tool_def=replace(
                tool.tool_def,
                description=(
                    f"Connected GitHub repository: {repository}. {tool.tool_def.description or ''}"
                    + (" Supply plain search terms; repository scope is added automatically."
                       if name in {"search_code", "search_issues", "search_pull_requests"} else "")
                ),
            ))
            for name, tool in selected.items()
        }

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[RunScope], tool: ToolsetTool[RunScope],
    ) -> Any:
        # Neither the provider catalog nor publication toolset carries the
        # host-authored classification needed by the native accounting contract.
        raise ToolFailed("Unclassified GitHub operations cannot run without inference accounting.")


class TokenConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr = Field(min_length=1, max_length=100_000)


class AccountTokenConnection(TokenConnection):
    base_url: str = Field(max_length=2048)
    account_scope: Literal["full"]


class PipingTokenConnection(TokenConnection):
    base_url: str = Field(max_length=2048, description="HTTPS endpoint ending in /api/v1/mcp.")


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


class PlanfixTokenConnection(TokenConnection):
    base_url: str = Field(max_length=2048)
    project_numbers: list[Annotated[int, Field(strict=True)]] = Field(min_length=1, max_length=100)
    write: bool = Field(default=False, strict=True, description="Consent to add comments in one project.")


class InfrastructureTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SSHTargetConnection(InfrastructureTarget):
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=22, ge=1, le=65_535)
    username: str = Field(min_length=1, max_length=32)
    private_key: str = Field(min_length=1, max_length=32_768)
    known_hosts: str = Field(min_length=1, max_length=32_768)
    read_units: list[str] = Field(default_factory=list, max_length=50)
    write_units: list[str] = Field(default_factory=list, max_length=50)
    write_paths: list[str] = Field(default_factory=list, max_length=50)


class SSHConnectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hosts: list[SSHTargetConnection] = Field(min_length=1, max_length=20)


class KubernetesConnectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_server: str = Field(max_length=2048)
    token: str = Field(min_length=1, max_length=8192)
    ca_pem: str = Field(default="", max_length=65_536)
    namespaces: list[str] = Field(min_length=1, max_length=MAX_KUBERNETES_NAMESPACES)
    kinds: list[str] = Field(min_length=1, max_length=8)


class APIConnectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(max_length=2048)
    token: str = Field(min_length=1, max_length=8192)
    paths: list[str] = Field(min_length=1, max_length=20)


INFRASTRUCTURE_BODIES = (SSHConnectionBody, KubernetesConnectionBody, APIConnectionBody)
InfrastructureConnectionBody = SSHConnectionBody | KubernetesConnectionBody | APIConnectionBody
INFRASTRUCTURE_BODY_BY_PROVIDER = {
    "ssh": SSHConnectionBody, "kubernetes": KubernetesConnectionBody, "api": APIConnectionBody,
}


ConnectionTokenInput = (
    AccountWriteConnection | AccountTokenConnection | PipingTokenConnection | YouTrackTokenConnection
    | IronRAGTokenConnection | PlanfixTokenConnection | InfrastructureConnectionBody | TokenConnection
)


class ConnectionSettings(BaseModel):
    """Provider-owned non-secret settings; absent fields do not apply to this type."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    base_url: str | None = None
    account_scope: Literal["full"] | None = None
    project_ids: list[str] | None = None
    project_numbers: list[int] | None = None
    library_refs: list[str] | None = None
    project_refs: list[str] | None = None
    verification_device_id: str | None = None
    write: bool | None = None
    host: str | None = None
    port: int | None = None
    username: str | None = None
    known_hosts: str | None = None
    read_units: list[str] | None = None
    api_server: str | None = None
    namespaces: list[str] | None = None
    kinds: list[str] | None = None
    ca_pem: str | None = None
    path_prefix: str | None = None


class ConnectionSettingsChange(BaseModel):
    """Edit non-secret settings; a blank token keeps the verified saved credential."""

    model_config = ConfigDict(extra="forbid")
    token: SecretStr | None = Field(default=None, min_length=1, max_length=100_000)
    base_url: str | None = Field(default=None, max_length=2048)
    account_scope: Literal["full"] | None = None
    project_ids: list[str] | None = Field(default=None, max_length=100)
    project_numbers: list[Annotated[int, Field(strict=True)]] | None = Field(default=None, max_length=100)
    library_refs: list[str] | None = Field(default=None, max_length=20)
    project_refs: list[str] | None = Field(default=None, max_length=20)
    verification_device_id: str | None = Field(default=None, max_length=64)
    write: bool | None = None
    host: str | None = Field(default=None, max_length=253)
    port: int | None = Field(default=None, ge=1, le=65_535)
    username: str | None = Field(default=None, max_length=32)
    known_hosts: str | None = Field(default=None, max_length=32_768)
    read_units: list[str] | None = Field(default=None, max_length=50)
    api_server: str | None = Field(default=None, max_length=2048)
    namespaces: list[str] | None = Field(default=None, max_length=MAX_KUBERNETES_NAMESPACES)
    kinds: list[str] | None = Field(default=None, max_length=8)
    ca_pem: str | None = Field(default=None, max_length=65_536)
    path_prefix: str | None = Field(default=None, max_length=1024)


class PolicyChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    read_only: bool
    excluded_tools: list[str] = Field(default_factory=list)


class CreateConnectionInstance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Provider
    name: str = Field(min_length=1, max_length=100)


class RenameConnectionInstance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)


class OrganizationConnectionResponse(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class OrganizationConnectionTool(OrganizationConnectionResponse):
    name: str
    write: bool
    requires_approval: bool
    description: str
    excluded: bool = False


class OrganizationConnectionRepository(OrganizationConnectionResponse):
    id: int
    full_name: str


class OrganizationConnectionPolicy(OrganizationConnectionResponse):
    enabled: bool
    read_only: bool
    read_only_enforced: bool = False
    checked_at: str | None
    check_status: str | None
    excluded_tools: list[str] = Field(default_factory=list)


class OrganizationConnection(OrganizationConnectionPolicy):
    """One actual named connection instance; credentials stay on the server."""

    id: str
    provider: Provider
    name: str
    connected: bool
    scope: Literal["organization"]
    generation: int
    oauth_configured: bool
    label: str
    updated_at: str | None
    identity: str
    tools: list[OrganizationConnectionTool]
    settings: ConnectionSettings | None = None
    account_scope: Literal["full"] | None = None
    reconnect_required: bool = False
    # GitHub only.
    repositories: list[OrganizationConnectionRepository] | None = None
    app_registered: bool | None = None


class ConnectionType(BaseModel):
    """A provider type and its non-secret enrollment capabilities."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    provider: Provider
    oauth_configured: bool
    token: bool
    account_scope: Literal["full"] | None = None
    write_consent: bool = False
    infrastructure: bool = False


class OrganizationConnectionConnected(OrganizationConnectionResponse):
    connected: bool
    label: str


class OrganizationConnectionDisconnected(OrganizationConnectionResponse):
    connected: bool


class OrganizationConnectionCheck(OrganizationConnectionResponse):
    healthy: bool
    label: str


class OrganizationConnectionOAuthStart(OrganizationConnectionResponse):
    url: str


def public_connection_instance(instance: dict[str, Any], policy: dict[str, Any], connectors: Any) -> dict[str, Any]:
    """Explicit instance identity and non-secret state; never the credential."""
    provider = instance["provider"]
    connected = bool(instance["connected"])
    return {
        "id": instance["instance_id"], "provider": provider, "name": instance["name"],
        "connected": connected, "generation": int(instance["generation"]),
        "oauth_configured": connectors.configured_oauth(provider),
        "label": instance.get("label") or "", "updated_at": instance.get("updated_at"),
        "identity": f"{provider} connection" if connected else "Not connected",
        "scope": "organization",
        "enabled": bool(policy["enabled"]), "read_only": bool(policy["read_only"]),
        "read_only_enforced": bool(policy.get("read_only_enforced", False)),
        "checked_at": policy.get("checked_at"), "check_status": policy.get("check_status"),
        "excluded_tools": list(policy["excluded_tools"]),
        "account_scope": None, "reconnect_required": False, "tools": [],
    }


def connection_type(connectors: Any, provider: str) -> dict[str, Any]:
    """Provider type capabilities; it never selects an account."""
    return {
        "provider": provider,
        "oauth_configured": connectors.configured_oauth(provider),
        "token": provider not in {"github", "glitchtip", "toolbox"},
        "account_scope": "full" if provider in ({"gitlab", "youtrack"} | set(ACCOUNT_SCOPED_ADAPTERS)) else None,
        "write_consent": provider in {"youtrack", "sonarqube"} or provider in INFRASTRUCTURE_PROVIDERS,
        "infrastructure": provider in INFRASTRUCTURE_PROVIDERS,
    }


def require_new_service_secret(provider: str, current: dict[str, Any], updated: dict[str, Any]) -> None:
    if current["base_url"] != updated["base_url"]:
        parse = READ_SERVICES[provider].configuration
        if parse(current).secret == parse(updated).secret:
            raise HTTPException(422, "Enter a new credential for the changed connection destination.")


def preserves_kubernetes_namespace_grants(
    current: dict[str, Any], updated: dict[str, Any], *,
    token_supplied: bool, policy: dict[str, Any],
) -> bool:
    """Only strict additions on a read-only, otherwise unchanged Kubernetes connection keep grants."""
    if token_supplied or not policy["enabled"] or not policy["read_only"]:
        return False
    if any(current.get(field) != updated.get(field) for field in ("api_server", "token", "kinds")):
        return False
    if current.get("ca_pem", "") != updated.get("ca_pem", ""):
        return False
    previous, proposed = current.get("namespaces"), updated.get("namespaces")
    if not isinstance(previous, list) or not isinstance(proposed, list) or not previous:
        return False
    return set(previous) < set(proposed)


class ConnectionRoute(APIRoute):
    def get_route_handler(self):
        from app.connector_errors import ConnectorError

        handler = super().get_route_handler()

        async def safe(request: Request):
            try:
                return await handler(request)
            except ConnectorError as error:
                return JSONResponse({"detail": str(error)}, status_code=502)
            except RequestValidationError as error:
                return JSONResponse(status_code=422, content={"detail": [
                    {key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()
                ]})
        return safe


def routes(service: ProductConnections) -> APIRouter:
    """Mount before native CRUD/dynamic connection-ID routes in product mode."""
    from app.connection_authority import (
        ADDITIVE_NAMESPACE_AUDIT_ACTION,
        revoke_connection,
        save_if_unchanged,
        set_policy,
    )
    from app.connector_errors import ConnectorError
    from app.github_setup import routes as github_routes
    from app.project_connections import gitlab_connection, project_connection
    from app.security import digest

    connectors, security, store = service.connectors, service.security, service.store

    async def authenticated(request: Request):
        await service.product.identity.authenticate(
            request, mutation=request.method not in {"GET", "HEAD", "OPTIONS"},
        )

    router = APIRouter(dependencies=[Depends(authenticated)], route_class=ConnectionRoute)

    def instance_guard(request: Request, *, instance_id: str, provider: str, generation: int,
                       mutation: bool):
        """Re-verify the admitted administrator and exact instance before transport."""
        async def guard() -> None:
            await source_database(security.require, request, mutation=mutation, admin=True)
            current = await source_database(connectors.instance, instance_id)
            if current["provider"] != provider or current["generation"] != generation:
                raise HTTPException(409, "The connection changed. Start again from Connections.")

        return guard

    from .toolbox_api import add_toolbox_routes

    add_toolbox_routes(router, service, instance_guard)
    canonical_github = github_routes(connectors, security, store, service.settings)

    def offloaded_github(original: Any, path: str):
        @wraps(original)
        async def endpoint(**kwargs: Any):
            request = kwargs["request"]
            await source_database(
                security.require, request, mutation=request.method not in {"GET", "HEAD", "OPTIONS"}, admin=True,
            )
            # These source routes use body()/JSON only, never streaming. Read
            # the ASGI body on its owning loop before entering source helpers.
            await request.body()

            async def invoke(bound: Any):
                source_router = github_routes(bound, security, store, service.settings)
                selected = next(
                    route.endpoint for route in source_router.routes
                    if isinstance(route, APIRoute) and route.path == path and request.method in (route.methods or set())
                )
                return await selected(**kwargs)

            # Preserve the source service's process-local setup serialization;
            # database CAS/source authority remain the cross-process fences.
            async with connectors.github.setup_lock:
                return await service.execution.call(invoke)
        return endpoint

    for route in canonical_github.routes:
        if isinstance(route, APIRoute):
            router.add_api_route(
                route.path, offloaded_github(route.endpoint, route.path), methods=list(route.methods or {"GET"}),
                name=route.name, status_code=route.status_code,
                response_model=route.response_model, operation_id=route.operation_id,
                openapi_extra=route.openapi_extra, include_in_schema=route.include_in_schema,
            )
    personal_callback = connectors.personal_slack.routes(router)

    @router.get("/api/product/connections", operation_id="listOrganizationConnections")
    async def accounts(request: Request) -> list[OrganizationConnection]:
        await source_database(security.require, request)
        return [OrganizationConnection.model_validate(row) for row in await service.accounts()]

    @router.get("/api/product/connection-types", operation_id="listConnectionTypes")
    async def connection_types(request: Request) -> list[ConnectionType]:
        await source_database(security.require, request)
        return [
            ConnectionType.model_validate(connection_type(connectors, provider))
            for provider in PROVIDERS
        ]

    @router.post("/api/product/connections", operation_id="createConnectionInstance")
    async def create(body: CreateConnectionInstance, request: Request) -> OrganizationConnection:
        await source_database(security.require, request, mutation=True, admin=True)
        created = await source_database(connectors.create_instance, body.provider, body.name)
        instance = await source_database(connectors.instance, created["instance_id"])
        policy = await source_database(connectors.policy, created["instance_id"])
        return OrganizationConnection.model_validate(public_connection_instance(instance, policy, connectors))

    @router.patch("/api/product/connections/{instance_id}", operation_id="renameConnectionInstance")
    async def rename(instance_id: str, body: RenameConnectionInstance, request: Request) -> OrganizationConnection:
        await source_database(security.require, request, mutation=True, admin=True)
        instance = await source_database(connectors.rename_instance, instance_id, body.name)
        policy = await source_database(connectors.policy, instance_id)
        return OrganizationConnection.model_validate(public_connection_instance(instance, policy, connectors))

    @router.put(
        "/api/product/connections/{instance_id}/credentials", operation_id="connectOrganizationConnection",
    )
    async def connect(instance_id: str, body: ConnectionTokenInput, request: Request) -> OrganizationConnectionConnected:
        await source_database(security.require, request, mutation=True, admin=True)
        instance = await source_database(connectors.instance, instance_id)
        provider = instance["provider"]
        generation = instance["generation"]
        expected = await source_database(connectors.connection_revision, instance_id)
        guard = instance_guard(
            request, instance_id=instance_id, provider=provider, generation=generation, mutation=True,
        )
        if provider == "github":
            raise HTTPException(400, "Install the organization GitHub App; raw tokens are not accepted.")
        if provider == "glitchtip":
            raise HTTPException(400, "Authorize GlitchTip through its read-only OAuth MCP flow.")
        if provider == "toolbox":
            raise HTTPException(422, "Publish the selected tools from Data sources.")
        account_write = isinstance(body, AccountWriteConnection)
        full_youtrack = provider == "youtrack" and isinstance(body, AccountTokenConnection)
        # A credential alone does not grant writes.
        write_consent = (
            (provider in {"youtrack", "sonarqube"} and account_write and body.write)
            or (provider == "planfix" and isinstance(body, PlanfixTokenConnection) and body.write)
        )
        expected_body = {
            "gitlab": AccountTokenConnection, "ironrag": IronRAGTokenConnection,
            "youtrack": (AccountWriteConnection if account_write
                         else AccountTokenConnection if full_youtrack else YouTrackTokenConnection),
            "piping": PipingTokenConnection,
            "planfix": PlanfixTokenConnection,
            "sonarqube": AccountWriteConnection,
            **dict.fromkeys(READ_SERVICES, AccountTokenConnection),
            **INFRASTRUCTURE_BODY_BY_PROVIDER,
        }.get(provider, TokenConnection)
        if type(body) is not expected_body:
            raise HTTPException(422, f"Use the explicit {provider} connection form.")

        async def save(verified: dict[str, Any]) -> OrganizationConnectionConnected:
            if provider in READ_SERVICES and expected is not None:
                previous = await service.execution.call(
                    lambda bound: bound.credentials(instance_id), authorize=guard,
                )
                require_new_service_secret(provider, previous, verified)
            label = await service.execution.call(
                lambda bound: bound.verify(provider, verified), authorize=guard,
            )
            await service.product.identity.require_request_current(request)
            # Save the new credential and its starting policy in one transaction.
            await guard()
            await source_database(
                save_if_unchanged, store, security, instance_id, verified, label, expected,
                expected_generation=generation,
                read_only=(False if write_consent or provider == "piping" else True if (
                    full_youtrack or provider in INFRASTRUCTURE_PROVIDERS or provider in READ_SERVICES
                    or provider in {"sonarqube", "planfix"}
                ) else None),
                audit_action="Connected for the organization",
            )
            return OrganizationConnectionConnected(connected=True, label=label)

        if isinstance(body, INFRASTRUCTURE_BODIES):
            # The saved envelope holds only the exact admitted target; dispatch
            # narrows it again before any provider call.
            from app.infrastructure_connections import CONNECTIONS

            try:
                connection = CONNECTIONS[provider](body.model_dump())
            except ConnectorError as error:
                raise HTTPException(422, str(error)) from None
            return await save(connection.as_credentials())
        if isinstance(body, PipingTokenConnection):
            try:
                config = piping_mcp_connection({"base_url": body.base_url, "token": body.token.get_secret_value()})
            except ConnectorError as error:
                raise HTTPException(422, str(error)) from None
            return await save({"base_url": config.base_url, "token": config.token, "kind": "personal"})

        value = {"access_token": body.token.get_secret_value().strip(), "kind": "personal"}
        if isinstance(body, AccountTokenConnection):
            try:
                account_credentials = {
                    "base_url": body.base_url, "account_scope": body.account_scope,
                    "token": body.token.get_secret_value(),
                    **({"write": body.write} if provider == "sonarqube" and isinstance(body, AccountWriteConnection)
                       else {"write": True} if write_consent else {}),
                }
                if full_youtrack:
                    account = project_connection(provider, account_credentials)
                else:
                    parse_account = gitlab_connection if provider == "gitlab" else ACCOUNT_SCOPED_ADAPTERS[provider]
                    account = parse_account(account_credentials)
            except ConnectorError as error:
                raise HTTPException(422, str(error)) from None
            value = {
                "base_url": account.base_url, "account_scope": "full",
                "token": account.token, "kind": "personal",
                **({"write": account.write} if provider == "sonarqube" and isinstance(account, SonarQubeConnection)
                   else {"write": True} if write_consent else {}),
            }
        if isinstance(body, YouTrackTokenConnection):
            try:
                config = project_connection(provider, {
                    "base_url": body.base_url,
                    "project_ids": body.project_ids,
                    "token": body.token.get_secret_value(),
                })
            except ConnectorError as error:
                raise HTTPException(422, str(error)) from None
            value = {
                "base_url": config.base_url, "project_ids": list(config.project_ids),
                "token": config.token, "kind": "personal",
            }
        if isinstance(body, IronRAGTokenConnection):
            from app.ironrag import ironrag_connection

            try:
                selected_library = ironrag_connection({
                    "base_url": body.base_url,
                    "library_refs": body.library_refs,
                    "api_key": body.token.get_secret_value(),
                })
            except ConnectorError as error:
                raise HTTPException(422, str(error)) from None
            value = {
                "base_url": selected_library.base_url,
                "library_refs": list(selected_library.library_refs),
                "api_key": selected_library.api_key,
                "kind": "personal",
            }
        if isinstance(body, PlanfixTokenConnection):
            try:
                planfix_config = planfix_connection({
                    "base_url": body.base_url,
                    "project_numbers": body.project_numbers,
                    "write": body.write,
                    "token": body.token.get_secret_value(),
                    "kind": "personal",
                })
            except ConnectorError as error:
                raise HTTPException(422, str(error)) from None
            value = {
                "base_url": planfix_config.base_url,
                "project_numbers": list(planfix_config.project_numbers),
                **({"write": True} if planfix_config.write else {}),
                "token": planfix_config.token,
                "kind": "personal",
            }
        return await save(value)

    @router.put(
        "/api/product/connections/{instance_id}/settings", operation_id="updateOrganizationConnectionSettings",
    )
    async def update_settings(
        instance_id: str, body: ConnectionSettingsChange, request: Request,
    ) -> OrganizationConnectionConnected:
        await source_database(security.require, request, mutation=True, admin=True)
        instance = await source_database(connectors.instance, instance_id)
        provider, generation = instance["provider"], instance["generation"]
        expected = await source_database(connectors.connection_revision, instance_id)
        guard = instance_guard(
            request, instance_id=instance_id, provider=provider, generation=generation, mutation=True,
        )
        from app.connector_errors import ConnectorError
        from app.piping_mcp import piping_mcp_connection
        from app.project_connections import (
            carried_write_consent,
            gitlab_connection,
            project_connection,
            sonarqube_connection,
        )

        allowed = {
            "ironrag": {"base_url", "library_refs"},
            "glitchtip": {"base_url", "project_refs"},
            "planfix": {"base_url", "project_numbers"},
            "youtrack": {"base_url", "account_scope", "project_ids", "write"},
            "gitlab": {"base_url"},
            "piping": {"base_url", "verification_device_id"},
            "sonarqube": {"base_url", "write"},
            **dict.fromkeys(READ_SERVICES, frozenset({"base_url"})),
            "ssh": {"host", "port", "username", "known_hosts", "read_units"},
            "kubernetes": {"api_server", "namespaces", "kinds", "ca_pem"},
            "api": {"base_url", "path_prefix"},
        }.get(provider)
        if allowed is None:
            raise HTTPException(422, "This connector type has no editable connection settings.")
        provided = {
            name for name, value in body.model_dump(exclude_unset=True).items()
            if name != "token" and value is not None
        }
        if provided - allowed:
            raise HTTPException(422, f"Unsupported settings for {provider}: {', '.join(sorted(provided - allowed))}.")

        current = await service.execution.call(
            lambda bound: bound.credentials(instance_id), authorize=guard,
        )
        token = body.token.get_secret_value() if body.token is not None else None

        def supplied(name: str, key: str | None = None):
            value = getattr(body, name)
            return current.get(key or name) if value is None else value

        value: dict[str, Any]
        try:
            if provider == "planfix":
                previous = planfix_connection(current)
                planfix_config = planfix_connection({
                    "base_url": supplied("base_url"),
                    "project_numbers": (body.project_numbers if body.project_numbers is not None
                                        else current.get("project_numbers")),
                    "token": token if token is not None else current.get("token"),
                    "kind": "personal",
                })
                write = carried_write_consent(
                    previous.write,
                    (previous.base_url, previous.project_numbers, previous.token),
                    (planfix_config.base_url, planfix_config.project_numbers, planfix_config.token),
                    None,
                )
                value = {
                    "base_url": planfix_config.base_url,
                    "project_numbers": list(planfix_config.project_numbers),
                    **({"write": True} if write else {}),
                    "token": planfix_config.token,
                    "kind": "personal",
                }
                read_only = None if write else True
            elif provider == "ironrag":
                from app.ironrag import ironrag_connection
                config = ironrag_connection({
                    "base_url": supplied("base_url"),
                    "api_key": token if token is not None else current.get("api_key"),
                    "library_refs": body.library_refs if body.library_refs is not None else current.get("library_refs"),
                })
                value = {
                    "base_url": config.base_url, "library_refs": list(config.library_refs),
                    "api_key": config.api_key, "kind": "personal",
                }
                read_only = None
            elif provider == "youtrack":
                if body.project_ids is not None:
                    account_scope = None
                else:
                    account_scope = body.account_scope or (
                        "full" if current.get("account_scope") == "full" else None
                    )
                if account_scope == "full":
                    raw = {
                        "base_url": supplied("base_url"), "token": token if token is not None else current.get("token"),
                        "account_scope": "full", "kind": "personal",
                        "write": carried_write_consent(
                            current.get("write"),
                            {"base_url": current.get("base_url"),
                             "account_scope": current.get("account_scope"),
                             "project_ids": list(current.get("project_ids") or [])},
                            {"base_url": supplied("base_url"), "account_scope": "full", "project_ids": []},
                            body.write,
                        ),
                    }
                    config = project_connection(provider, raw)
                    value = {
                        "base_url": config.base_url, "account_scope": "full", "token": config.token,
                        "kind": "personal", "write": config.write,
                    }
                    read_only = not config.write
                else:
                    projects = body.project_ids if body.project_ids is not None else current.get("project_ids")
                    write = carried_write_consent(
                        current.get("write"),
                        {"base_url": current.get("base_url"),
                         "account_scope": current.get("account_scope"),
                         "project_ids": list(current.get("project_ids") or [])},
                        {"base_url": supplied("base_url"), "account_scope": None,
                         "project_ids": list(projects or [])},
                        body.write,
                    )
                    config = project_connection(provider, {
                        "base_url": supplied("base_url"),
                        "project_ids": projects,
                        "write": write,
                        "token": token if token is not None else current.get("token"), "kind": "personal",
                    })
                    value = {
                        "base_url": config.base_url, "project_ids": list(config.project_ids),
                        "token": config.token, "kind": "personal",
                        **({"write": True} if config.write else {}),
                    }
                    read_only = not config.write
            elif provider == "gitlab" or provider in ACCOUNT_SCOPED_ADAPTERS:
                raw = {
                    "base_url": supplied("base_url"), "account_scope": "full", "kind": "personal",
                    "token": token if token is not None else current.get("token"),
                }
                if provider == "sonarqube":
                    raw["write"] = body.write if body.write is not None else current.get("write") is True
                    sonar_config = sonarqube_connection(raw)
                    config = sonar_config
                    read_only = not sonar_config.write
                    write_value = {"write": sonar_config.write}
                else:
                    parse_account = gitlab_connection if provider == "gitlab" else ACCOUNT_SCOPED_ADAPTERS[provider]
                    config = parse_account(raw)
                    read_only = True if provider in READ_SERVICES else None
                    write_value = {}
                value = {
                    "base_url": config.base_url, "account_scope": "full", "token": config.token, "kind": "personal",
                    **write_value,
                }
            elif provider == "glitchtip":
                from app.glitchtip import glitchtip_connection

                config = glitchtip_connection({
                    "base_url": supplied("base_url"),
                    "token": token if token is not None else current.get("token"),
                    "project_refs": body.project_refs if body.project_refs is not None else current.get("project_refs"),
                    "refresh_token": current.get("refresh_token"),
                    "expires_at": current.get("expires_at"),
                    "kind": "oauth",
                })
                value = {"base_url": config.base_url, "token": config.token, "kind": "oauth",
                         "project_refs": list(config.project_refs)}
                if config.refresh_token:
                    value["refresh_token"] = config.refresh_token
                if config.expires_at:
                    value["expires_at"] = config.expires_at
                read_only = True
            elif provider == "piping":
                config = piping_mcp_connection({
                    "base_url": supplied("base_url"), "token": token if token is not None else current.get("token"),
                    "kind": "personal",
                })
                value = {"base_url": config.base_url, "token": config.token, "kind": "personal"}
                device = supplied("verification_device_id")
                if device:
                    value["verification_device_id"] = device
                read_only = False
            else:
                from app.infrastructure_connections import CONNECTIONS

                if provider == "ssh":
                    hosts = current.get("hosts") or []
                    if len(hosts) != 1:
                        raise HTTPException(422, "Settings editing supports one SSH host; reconnect to change a multi-host connection.")
                    host = hosts[0]
                    payload = {"hosts": [{
                        "host": body.host if body.host is not None else host.get("host"),
                        "port": body.port if body.port is not None else host.get("port", 22),
                        "username": body.username if body.username is not None else host.get("username"),
                        "private_key": token if token is not None else host.get("private_key"),
                        "known_hosts": body.known_hosts if body.known_hosts is not None else host.get("known_hosts"),
                        "read_units": body.read_units if body.read_units is not None else host.get("read_units") or [],
                        "write_units": host.get("write_units") or [],
                        "write_paths": host.get("write_paths") or [],
                    }]}
                elif provider == "kubernetes":
                    payload = {
                        "api_server": body.api_server if body.api_server is not None else current.get("api_server"),
                        "token": token if token is not None else current.get("token"),
                        "ca_pem": body.ca_pem if body.ca_pem is not None else current.get("ca_pem", ""),
                        "namespaces": body.namespaces if body.namespaces is not None else current.get("namespaces"),
                        "kinds": body.kinds if body.kinds is not None else current.get("kinds"),
                    }
                else:
                    paths = current.get("paths") or []
                    if len(paths) != 1:
                        raise HTTPException(422, "Settings editing supports one API path; reconnect to change a multi-path connection.")
                    payload = {
                        "base_url": body.base_url if body.base_url is not None else current.get("base_url"),
                        "token": token if token is not None else current.get("token"),
                        "paths": [body.path_prefix if body.path_prefix is not None else (paths[0] if paths else None)],
                    }
                connection = CONNECTIONS[provider](payload)
                value = connection.as_credentials()
                read_only = None
        except ConnectorError as error:
            raise HTTPException(422, str(error)) from None

        if provider == "ssh":
            before = (current.get("hosts") or [{}])[0]
            after = value["hosts"][0]
            destination_changed = any(
                before.get(field, 22 if field == "port" else None) != after.get(field)
                for field in ("host", "port", "username", "known_hosts")
            )
            previous_secret = (before.get("private_key") or "").strip()
            resulting_secret = (after.get("private_key") or "").strip()
        else:
            fields = {
                "ironrag": ("base_url",),
                "glitchtip": ("base_url",),
                "planfix": ("base_url",),
                "youtrack": ("base_url",),
                "gitlab": ("base_url",),
                **dict.fromkeys(ACCOUNT_SCOPED_ADAPTERS, ("base_url",)),
                "piping": ("base_url", "verification_device_id"),
                "kubernetes": ("api_server", "ca_pem"),
                "api": ("base_url", "paths"),
            }[provider]
            destination_changed = any(current.get(field) != value.get(field) for field in fields)
            secret_field = "api_key" if provider == "ironrag" else "token"
            previous_secret = current.get(secret_field)
            resulting_secret = value.get(secret_field)
        if provider in READ_SERVICES:
            require_new_service_secret(provider, current, value)
        elif destination_changed and (token is None or resulting_secret == previous_secret):
            raise HTTPException(422, "Enter a new credential for the changed connection destination.")

        preserve_authority = False
        if provider == "kubernetes":
            policy = await source_database(connectors.policy, instance_id)
            preserve_authority = preserves_kubernetes_namespace_grants(
                current, value, token_supplied=token is not None, policy=policy,
            )

        label = await service.execution.call(
            lambda bound: bound.verify(provider, value), authorize=guard,
        )
        await service.product.identity.require_request_current(request)
        await guard()
        await source_database(
            save_if_unchanged, store, security, instance_id, value, label, expected,
            expected_generation=generation, read_only=read_only,
            preserve_authority=preserve_authority,
            audit_action=(ADDITIVE_NAMESPACE_AUDIT_ACTION if preserve_authority
                          else "Updated organization connection settings"),
        )
        return OrganizationConnectionConnected(connected=True, label=label)

    @router.delete(
        "/api/product/connections/{instance_id}", operation_id="disconnectOrganizationConnection",
    )
    async def disconnect(
        instance_id: str, request: Request, expected_generation: int = Query(ge=1),
    ) -> OrganizationConnectionDisconnected:
        await source_database(security.require, request, mutation=True, admin=True)
        try:
            await source_database(
                revoke_connection, store, instance_id, expected_generation=expected_generation,
                audit_action="Disconnected from the organization",
            )
        except ConnectorError as error:
            raise HTTPException(404 if error.code == "connection_not_found" else 409, str(error)) from None
        return OrganizationConnectionDisconnected(connected=False)

    @router.patch(
        "/api/product/connections/{instance_id}/policy", operation_id="updateOrganizationConnectionPolicy",
    )
    async def policy(instance_id: str, body: PolicyChange, request: Request) -> OrganizationConnectionPolicy:
        await source_database(security.require, request, mutation=True, admin=True)
        from app.connectors import TOOLS

        instance = await source_database(connectors.instance, instance_id)
        provider = instance["provider"]
        if provider == "piping" and (body.read_only or body.excluded_tools):
            raise HTTPException(422, "Set tool permissions on the token in Piping.")
        if provider == "toolbox":
            current = await source_database(connectors.policy, instance_id)
            if body.read_only != current["read_only"] or set(body.excluded_tools) != set(current["excluded_tools"]):
                raise HTTPException(422, "Toolbox permissions come from the published source.")
        if not body.read_only and await source_database(connectors.read_only_enforced, instance_id):
            raise HTTPException(422, "This connection only supports read access.")
        canonical = sorted(set(body.excluded_tools))
        known = {name for name, spec in TOOLS.items() if spec[0] == provider}
        if any(name not in known for name in canonical):
            raise HTTPException(422, "Excluded tools must name operations of this provider.")
        await source_database(
            set_policy, store, security, instance_id, body.enabled, body.read_only, canonical,
            expected_generation=instance["generation"],
            audit_action="Updated organization connection policy",
        )
        return OrganizationConnectionPolicy.model_validate(await source_database(connectors.policy, instance_id))

    @router.post(
        "/api/product/connections/{instance_id}/check", operation_id="checkOrganizationConnection",
    )
    async def check(instance_id: str, request: Request) -> OrganizationConnectionCheck:
        await source_database(security.require, request, mutation=True, admin=True)
        instance = await source_database(connectors.instance, instance_id)
        provider, generation = instance["provider"], instance["generation"]
        guard = instance_guard(
            request, instance_id=instance_id, provider=provider, generation=generation, mutation=True,
        )

        async def record(status: str) -> None:
            await guard()
            try:
                await source_database(
                    connectors.record_check, instance_id, status, expected_generation=generation,
                )
            except ConnectorError as error:
                raise HTTPException(
                    404 if error.code == "connection_not_found" else 409, str(error),
                ) from None

        # The captured generation is authoritative for this health write; a
        # replacement instance must never be marked from another instance's run.
        await guard()


        try:
            if provider == "github":
                async def refresh(bound: Any):
                    github = bound.github.for_instance(instance_id)
                    # The worker must bind the admitted generation for its own
                    # health write, not the replacement it may observe later.
                    github.enrollment_generation = generation
                    return await github.refresh_connection()
                await service.execution.call(refresh, authorize=guard)
                def targets(bound: Any) -> str:
                    return ", ".join(bound.github.for_instance(instance_id).targets())
                label = await source_database(targets, connectors)
            else:
                async def verify(bound: Any):
                    return await bound.verify(provider, await bound.credentials(instance_id))
                label = await service.execution.call(verify, authorize=guard)
        except ConnectorError:
            await record("needs_attention")
            raise
        await record("healthy")
        return OrganizationConnectionCheck(healthy=True, label=label)

    @router.post(
        "/api/product/connections/{instance_id}/oauth", operation_id="startOrganizationConnectionOAuth",
    )
    async def oauth(instance_id: str, request: Request) -> OrganizationConnectionOAuthStart:
        sid = await source_database(security.require, request, mutation=True, admin=True)
        instance = await source_database(connectors.instance, instance_id)
        provider = instance["provider"]
        if not connectors.configured_oauth(provider):
            raise HTTPException(409, "Configure this app's OAuth client or connect using a token.")
        state = secrets.token_urlsafe(32)
        await source_database(store.execute, "DELETE FROM oauth_states WHERE expires<?", (time.time(),))
        await source_database(
            store.execute,
            "INSERT INTO oauth_states(state_hash,provider,session_id,expires,instance_id,expected_generation) "
            "VALUES(?,?,?,?,?,?)",
            (digest(state), provider, digest(sid), time.time() + 600, instance_id, instance["generation"]),
        )
        return OrganizationConnectionOAuthStart(url=connectors.authorization_url(provider, state))

    @router.get("/oauth/{provider}/callback")
    async def callback(provider: Provider, request: Request, state: str = "", code: str = "", error: str = ""):
        if provider == "slack" and connectors.personal_slack.is_oauth_state(state):
            return await personal_callback(request, state=state, code=code, error=error)
        sid = await source_database(security.require, request, admin=True)

        def consume():
            with store.connect() as conn:
                return conn.execute(
                    """DELETE FROM oauth_states WHERE state_hash=? AND provider=?
                       AND session_id=? AND expires>? RETURNING instance_id,expected_generation""",
                    (digest(state), provider, digest(sid), time.time()),
                ).fetchone()

        row = await source_database(consume)
        if not row or not row["instance_id"] or row["expected_generation"] is None:
            raise HTTPException(400, "Expired or invalid connection request. Start again from Connections.")
        instance_id, generation = row["instance_id"], row["expected_generation"]

        # The browser session was checked by state consumption; re-verify it and
        # the exact instance/provider/generation before every provider transport
        # and before the final write.
        guard = instance_guard(
            request, instance_id=instance_id, provider=provider,
            generation=generation, mutation=False,
        )
        await guard()
        if error or not code:
            return RedirectResponse("/?connection=cancelled#connections", status_code=303)
        expected = await source_database(connectors.connection_revision, instance_id)
        await guard()
        value = await service.execution.call(
            lambda bound: bound.exchange(provider, code=code, state=state)
            if provider == "glitchtip" else bound.exchange(provider, code=code),
            authorize=guard,
        )
        await guard()
        label = await service.execution.call(
            lambda bound: bound.verify(provider, value), authorize=guard,
        )
        await service.product.identity.require_request_current(request)
        await guard()
        await source_database(
            save_if_unchanged, store, security, instance_id, value, label, expected,
            expected_generation=generation,
            read_only=True if provider == "glitchtip" else None,
            audit_action="Authorized an organization connection",
        )
        return RedirectResponse("/?connection=success#connections", status_code=303)

    return router
