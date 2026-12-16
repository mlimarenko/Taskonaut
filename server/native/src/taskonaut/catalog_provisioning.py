"""Explicit public gateway-model snapshot for a brokered worker without a gateway key.

The installer materializes one receipt into the protected installation state and
persists it with the existing ``write_state`` (restricted temporary descriptor,
atomic replacement, mode 0600). A worker that has no gateway key reads that
receipt without a network request. The receipt is an explicit provisioning
input: it is never a fallback after a refused key, a role error or any other
failed gateway request.

``read_provisioned_models`` raises ``GatewayCatalogError`` for a missing,
foreign or damaged receipt, which is the exception ``Runtime`` already handles by
leaving its catalog unavailable instead of advertising stale models. The receipt
is bound to the installation's protected scope and revision; the serving role
already refuses a state revision that differs from its build.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from .deployment_config import InstallationError, read_state
from .gateway_catalog import (
    MAX_CATALOG_MODELS,
    GatewayCatalogError,
    fetch_gateway_models,
    public_identifier,
)
from .inference_routes import InferenceRoute

if TYPE_CHECKING:
    from .settings import Settings

SNAPSHOT_FIELD = "gateway_catalog"
SNAPSHOT_PROTOCOL = 1
_RECEIPT_FIELDS = frozenset({
    "protocol", "endpoint", "installation", "root", "scope", "revision", "models",
})
_INCLUDED_RECEIPT_FIELDS = _RECEIPT_FIELDS | {"included_models"}


def protected_root(settings: Settings) -> Path:
    """The one protected installation directory that owns installation.json."""
    root = settings.installation_root if settings.product_mode == "existing" else settings.data_dir
    if root is None:
        raise InstallationError("The protected installation directory is missing.")
    return Path(root).absolute()


def gateway_endpoint(settings: Settings) -> str:
    return settings.gateway_url.strip().rstrip("/")


def needs_gateway(settings: Settings) -> bool:
    """Gateway presence comes from the configured endpoint, not a yet-unprovisioned model list."""
    return bool(gateway_endpoint(settings))


async def materialize(
    state: dict, settings: Settings, *, revision: str | None = None,
) -> tuple[str, ...] | None:
    """Read the catalog once and bind its receipt into the protected state value.

    Returning ``None`` means the installation has no gateway endpoint, so no
    receipt is written and no request is made. ``revision`` binds the receipt to
    an upgrade target before the state value is written. The caller persists
    ``state`` with the existing ``write_state`` inside the same operation.
    """
    if not needs_gateway(settings):
        state.pop(SNAPSHOT_FIELD, None)
        return None
    try:
        models = await fetch_gateway_models(settings.gateway_url, settings.gateway_key)
    except GatewayCatalogError as error:
        raise InstallationError(str(error)) from None
    identifiers = _validated_identifiers(models)
    included_identifiers: tuple[str, ...] = ()
    if settings.included_routes:
        try:
            included_models = await fetch_gateway_models(
                settings.gateway_url, settings.gateway_included_key,
            )
        except GatewayCatalogError as error:
            raise InstallationError(str(error)) from None
        included_identifiers = _validated_identifiers(included_models)
        available = set(included_identifiers)
        if any(route.model not in available for route in settings.included_routes):
            raise InstallationError(
                "An included-only model route is not available from its gateway credential."
            )
    require_listed(settings, identifiers, included_models=included_identifiers)
    state[SNAPSHOT_FIELD] = _receipt(
        settings, state, identifiers, revision,
        included_models=included_identifiers if settings.included_routes else None,
    )
    return identifiers


def _read_snapshot(settings: Settings) -> tuple[tuple[str, ...], tuple[str, ...]]:
    try:
        state = read_state({"DATA_DIR": str(protected_root(settings))})
    except InstallationError as error:
        raise GatewayCatalogError(str(error)) from None
    if state is None:
        raise GatewayCatalogError("The installation has no provisioned gateway model snapshot.")
    if state.get("phase") != "initialized":
        raise GatewayCatalogError("The provisioned gateway model snapshot requires an initialized installation.")
    receipt = state.get(SNAPSHOT_FIELD)
    if not isinstance(receipt, dict):
        raise GatewayCatalogError("The provisioned gateway model snapshot is missing or invalid.")
    from .settings import gateway_secret_values

    catalogs = _validated_receipt(receipt, settings, state)
    if any(secret in json.dumps(receipt, sort_keys=True) for secret in gateway_secret_values(settings)):
        raise GatewayCatalogError("The provisioned gateway model snapshot contains credential material.")
    return catalogs


def read_provisioned_models(settings: Settings) -> tuple[str, ...]:
    """Read the installer's metered snapshot without a request, a key or any fallback."""
    return _read_snapshot(settings)[0]


def read_provisioned_included_models(settings: Settings) -> tuple[str, ...]:
    return _read_snapshot(settings)[1]


def _validated_identifiers(models: Iterable[str]) -> tuple[str, ...]:
    identifiers = tuple(models)
    if len(identifiers) > MAX_CATALOG_MODELS or any(not public_identifier(value) for value in identifiers):
        raise InstallationError("The gateway model catalog contains an invalid public identifier.")
    if len(set(identifiers)) != len(identifiers):
        raise InstallationError("The gateway model catalog contains a duplicate public identifier.")
    return identifiers


def _pinned_routes(settings: Settings) -> tuple[InferenceRoute, ...]:
    """The default plus each active budget, acceptance and reviewer reference, independent of settings.models."""
    aliases = [settings.default_model] if settings.default_model else []
    if budget := settings.inference_budget:
        aliases.extend(tariff.alias for tariff in budget.tariffs)
    if acceptance := settings.inference_acceptance:
        aliases.append(acceptance.selection.model)
    if review := settings.acceptance_review:
        aliases.extend(item.model for item in review.model_selections())
    routes: list[InferenceRoute] = []
    for alias in dict.fromkeys(aliases):
        try:
            route = settings.policy_route(alias)
        except ValueError:
            if settings.model_routes:
                raise InstallationError(
                    "The default model or an active budget/acceptance route has no configured model route."
                ) from None
            # A gateway identifier without a declared route is its own model ID.
            route = InferenceRoute(alias=alias, model=alias, transport="litellm")
        if route.transport == "litellm" and route.model not in {item.model for item in routes}:
            routes.append(route)
    return tuple(routes)


def _pinned_models(settings: Settings) -> tuple[str, ...]:
    return tuple(route.model for route in _pinned_routes(settings))


def require_listed(
    settings: Settings, models: Iterable[str], *, included_models: Iterable[str] = (),
) -> None:
    """The default and each active budget, acceptance or reviewer reference must still be listed."""
    metered = set(models)
    included = set(included_models)
    for route in _pinned_routes(settings):
        available = included if route.included_only else metered
        if route.model not in available:
            raise InstallationError(
                "The default model or an active budget, acceptance or reviewer route is not available from the gateway."
            )


def _receipt(
    settings: Settings, state: dict, models: tuple[str, ...], revision: str | None,
    *, included_models: tuple[str, ...] | None = None,
) -> dict:
    from .settings import gateway_secret_values

    if any(
        secret in models or (included_models is not None and secret in included_models)
        for secret in gateway_secret_values(settings)
    ):
        raise InstallationError("The gateway model catalog returned the configured credential as a model.")
    for field in ("scope", "revision"):
        if not isinstance(state.get(field), str) or not state[field]:
            raise InstallationError("The protected installation state lacks its scope or revision.")
    receipt = {
        "protocol": SNAPSHOT_PROTOCOL,
        "endpoint": gateway_endpoint(settings),
        "installation": settings.installation_id,
        "root": str(protected_root(settings)),
        "scope": state["scope"],
        "revision": revision or state["revision"],
        "models": list(models),
    }
    if included_models is not None:
        receipt["included_models"] = list(included_models)
    return receipt


def _validated_receipt(
    receipt: dict, settings: Settings, state: dict,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    models = receipt.get("models")
    included_models = receipt.get("included_models", [])
    fields = _INCLUDED_RECEIPT_FIELDS if "included_models" in receipt else _RECEIPT_FIELDS
    strings = _RECEIPT_FIELDS - {"protocol", "models"}
    if (
        set(receipt) != fields
        or type(receipt.get("protocol")) is not int
        or receipt["protocol"] != SNAPSHOT_PROTOCOL
        or not isinstance(models, list)
        or not isinstance(included_models, list)
        or len(models) > MAX_CATALOG_MODELS
        or len(included_models) > MAX_CATALOG_MODELS
        or not all(public_identifier(value) for value in models)
        or not all(public_identifier(value) for value in included_models)
        or any(not isinstance(receipt.get(field), str) for field in strings)
    ):
        raise GatewayCatalogError(
            "The provisioned gateway model snapshot is invalid; re-run the installer provisioning step."
        )
    if len(set(models)) != len(models) or len(set(included_models)) != len(included_models):
        raise GatewayCatalogError("The provisioned gateway model snapshot is invalid.")
    if (
        receipt["endpoint"] != gateway_endpoint(settings)
        or receipt["installation"] != settings.installation_id
        or receipt["root"] != str(protected_root(settings))
        or receipt["scope"] != state.get("scope")
        or receipt["revision"] != state.get("revision")
    ):
        raise GatewayCatalogError(
            "The provisioned gateway model snapshot belongs to another installation, endpoint or release; "
            "re-run the installer provisioning step."
        )
    return tuple(models), tuple(included_models)
