"""Bounded connection checks for Docker installations."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import cast

import httpx
import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import InvalidToken
from grpclib import GRPCError
from pydantic import ValidationError
from pydantic_settings import BaseSettings, EnvSettingsSource
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import Client
from temporalio.service import RPCError

from .catalog_provisioning import needs_gateway, require_listed
from .deployment_config import InstallationError
from .gateway_catalog import GatewayCatalogError, fetch_gateway_models
from .product_config import ProductConfigurationError, load_product_config
from .security import Security
from .settings import RETIRED_SUBSCRIPTION_ROUTE, Settings
from .storage import ObjectStore


def settings(values: Mapping[str, str]) -> Settings:
    """Read only this installation's snapshot through the canonical runtime schemas."""
    snapshot = {name.lower(): value for name, value in values.items() if name.lower() != "installation_root"}

    class SnapshotSource(EnvSettingsSource):
        def _load_env_vars(self) -> Mapping[str, str | None]:
            return snapshot

    class SnapshotSettings(Settings):
        @classmethod
        def settings_customise_sources(
            cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
        ):
            return init_settings, SnapshotSource(settings_cls)

    try:
        product = load_product_config(values)
        overrides = product.native_overrides() if product.product_mode == "existing" else {}
        return cast(Settings, cast(type[BaseSettings], SnapshotSettings)(_env_file=None, **overrides))
    except ProductConfigurationError as error:
        raise InstallationError(str(error)) from None
    except (ValueError, TypeError) as error:
        if isinstance(error, ValidationError) and any(
            RETIRED_SUBSCRIPTION_ROUTE in item["msg"]
            for item in error.errors(include_input=False, include_context=False, include_url=False)
        ):
            # Explain the supported fix without promising an in-product login.
            raise InstallationError(RETIRED_SUBSCRIPTION_ROUTE) from None
        if isinstance(error, ValidationError) and any(
            item["loc"][:1] == ("TASKONAUT_BRANDING",)
            for item in error.errors(include_input=False, include_context=False, include_url=False)
        ):
            raise InstallationError("Invalid TASKONAUT_BRANDING; check the name, PNG mark and accent.") from None
        # Pydantic and environment parsing errors may contain submitted credentials.
        raise InstallationError("Invalid runtime configuration; check model routes and compute policy.") from None


async def temporal(values: Mapping[str, str]) -> Client:
    client = await Client.connect(
        values["TEMPORAL_ADDRESS"], namespace=values["TEMPORAL_NAMESPACE"],
        tls=values.get("TEMPORAL_TLS", "true").lower() == "true",
        api_key=values.get("TEMPORAL_API_KEY") or None,
    )
    await client.workflow_service.describe_namespace(DescribeNamespaceRequest(
        namespace=values["TEMPORAL_NAMESPACE"],
    ))
    return client


def validate(values: Mapping[str, str]) -> Settings:
    """Validate configuration without opening service connections."""
    configured = settings(values)
    try:
        configured.validate_worker()
    except ValueError as error:
        raise InstallationError(str(error)) from None
    return configured


async def check(
    values: Mapping[str, str], *, providers: bool = True, catalog: tuple[str, ...] | None = None,
) -> dict[str, str]:
    report = {}
    configured = validate(values)
    component = "postgres"
    try:
        async with asyncio.timeout(90):
            async with await psycopg.AsyncConnection.connect(
                values["TASKONAUT_DATABASE_URL"], connect_timeout=5,
            ) as connection:
                await connection.execute("SELECT 1")
            report[component] = "connected"
            component = "object_storage"
            objects = ObjectStore(configured, Security(configured.master_key))
            marker = b"Taskonaut Docker installation storage check v1"
            reference = await objects.put(marker)
            if await objects.get(reference) != marker:
                raise InstallationError("The storage round trip returned different bytes.")
            report[component] = "verified"
            component = "temporal"
            await temporal(values)
            report[component] = "namespace_verified"
            if providers:
                if needs_gateway(configured):
                    component = "gateway"
                    try:
                        listed = catalog if catalog is not None else await fetch_gateway_models(
                            configured.gateway_url, configured.gateway_key,
                        )
                        included_listed: tuple[str, ...] = ()
                        if configured.included_routes:
                            included_listed = await fetch_gateway_models(
                                configured.gateway_url,
                                configured.gateway_key_for(configured.included_routes[0]),
                            )
                            available = set(included_listed)
                            if any(
                                route.model not in available for route in configured.included_routes
                            ):
                                raise InstallationError(
                                    "An included-only model route is not listed by its gateway credential."
                                )
                        # Bind the fetched lists before reading the route table: an
                        # unprovisioned Settings has no models and must not skip the check.
                        configured.provision_models(listed, included_ids=included_listed)
                        require_listed(configured, listed, included_models=included_listed)
                    except GatewayCatalogError as error:
                        raise InstallationError(str(error)) from None
                    except ValueError as error:
                        raise InstallationError(str(error)) from None
                    report[component] = "model_listed"
                from .runner_control import RunnerControl
                component = "runner"
                if configured.runner_capacity:
                    # Prepared capacity allocates new work; saved bindings only
                    # resolve existing workspace references, so their endpoints
                    # are not live prerequisites for this installation.
                    report[component] = "capacity_configured"
                elif configured.runner_bindings:
                    for binding in configured.runner_bindings:
                        for mode in (("shell", "desktop") if binding.desktop_url is not None else ("shell",)):
                            await RunnerControl(configured).get(binding.workspace_id, scope=binding.scope, mode=mode)
                    report[component] = "verified"
                else:
                    # Configuration is not evidence of virgin storage or readiness.
                    report[component] = "unassigned"
        return report
    except InstallationError:
        raise
    except (
        OSError, ValueError, RuntimeError, KeyError, psycopg.Error, BotoCoreError, ClientError,
        InvalidToken, httpx.HTTPError, RPCError, GRPCError,
    ):
        raise InstallationError(
            f"The {component} check failed; verify its endpoint, credentials, permissions, and network access."
        ) from None
