"""Reject retired configuration names at the settings input boundary."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class LegacyConfigurationError(ValueError):
    pass


def reject_legacy_configuration(*sources: Mapping[str, object]) -> None:
    """Inspect both selected dotenv and environment keys, without reading values."""
    for name in ("PASSWORD_LOGIN_ENABLED", "AUTH_LOGIN_POLICY"):
        if any(isinstance(key, str) and key.upper() == name for source in sources for key in source):
            raise LegacyConfigurationError(f"Remove retired {name}; use AUTH_LOGIN_POLICY_BOOTSTRAP for offline provisioning.")
    if any(isinstance(key, str) and key.upper().startswith("MOYAI_") for source in sources for key in source):
        raise LegacyConfigurationError(
            "Retired MOYAI_ configuration detected; use TASKONAUT_ settings instead."
        )


def guarded_configuration_sources(*sources: Any) -> tuple[Any, ...]:
    """Check raw environment and selected dotenv keys before Pydantic filters them.

    Checking the resulting settings alone misses retired aliases: a settings
    source can discard them before validation and select a fresh database.
    Source order and explicit caller-selected dotenv files remain unchanged.
    """
    for source in sources:
        reject_legacy_configuration(getattr(source, "env_vars", {}), getattr(source, "init_kwargs", {}))
    return sources
