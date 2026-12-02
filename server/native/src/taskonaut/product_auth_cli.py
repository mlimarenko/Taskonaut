"""Bounded native sign-in-policy operator transport; no runtime/agent construction.

The authenticated Settings route and this command share one mutation owner
(``app.authentication.apply_policy_in``). This module only adds verified
deployment authority, an explicit expected policy version, an administrator
check and a JSON receipt:

    python -m taskonaut.product_auth_cli status
    python -m taskonaut.product_auth_cli policy

Each command reads one bounded JSON document from stdin. The product schema row
durably records ``operator:<email>`` in ``updated_by`` and the change time in
``updated_at``. The ``reason`` field is receipt-only: it is returned to the
caller and is not stored, so the invoking operator or evidence owner must retain
the printed receipt.

This is deployment/operator authority over the installation policy. The named
actor is not authenticated by the command and the resulting password session is
not that person's interactive login.
No credential value is read, printed or stored here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .product_config import ProductConfig, ProductConfigurationError, load_product_config
from .product_deployment import ProductDeploymentError, require_startable

MODE = Literal["local", "sso", "both"]


class AuthOperatorError(RuntimeError):
    """Safe operator-facing refusal; never contains configuration or secrets."""


class AuthScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    protocol: Literal[1] = 1
    native_schema: str = Field(min_length=1, max_length=63)
    product_schema: str = Field(min_length=1, max_length=63)


class AuthPolicyCommand(AuthScope):
    mode: MODE
    expected_revision: int = Field(ge=1)
    expected_policy: MODE | None = None
    actor: str = Field(min_length=3, max_length=254)
    reason: str = Field(min_length=3, max_length=500)


def verify_scope(config: ProductConfig, body: AuthScope) -> ProductConfig:
    """Refuse anything but the deployment's own existing-product API role."""
    if config.product_mode != "existing":
        raise AuthOperatorError("Sign-in policy operations require existing-product configuration.")
    require_startable(config)
    if config.role != "api":
        raise AuthOperatorError("Sign-in policy changes run in the API role that serves browser authentication.")
    if body.native_schema != config.native_schema or body.product_schema != config.product_schema:
        raise AuthOperatorError("The requested schema scope is not this installation.")
    if not config.product_schema:
        raise AuthOperatorError("The product schema is not configured for this installation.")
    return config


def _store(config: ProductConfig, settings: Any):
    from app.database import PostgresDatabase

    return PostgresDatabase(
        config.database_url, config.product_schema or "",
        application_instance=False, pool_size=1, runtime_role="api",
        runtime_settings=settings, schema_mode="verify",
    )


def _status(conn, settings: Any, roles: Any) -> dict[str, Any]:
    from app.authentication import policy_in, readiness_in, supported_modes

    conn.begin_authority()
    policy = policy_in(conn)
    local, sso = readiness_in(conn, settings, roles)
    shared = conn.execute("SELECT * FROM users WHERE id=?", ("shared:password:admin",)).fetchone()
    return {
        "command": "status",
        "login_policy": policy.login_policy,
        "revision": policy.revision,
        "local_ready": local,
        "sso_ready": sso,
        "supported_modes": supported_modes(settings, local, sso),
        "password_configured": bool(settings.workspace_password),
        "shared_admin_present": bool(shared),
        "admins": sorted(roles.admins_in(conn)),
    }


def _policy(conn, settings: Any, roles: Any, body: AuthPolicyCommand) -> dict[str, Any]:
    from app.authentication import apply_policy_in, policy_in

    actor = body.actor.strip().lower()
    conn.begin_write()
    if actor not in roles.admins_in(conn):
        raise AuthOperatorError("The named operator is not an enabled organization administrator.")
    before = policy_in(conn)
    if body.expected_policy is not None and body.expected_policy != before.login_policy:
        raise AuthOperatorError("The stored sign-in policy is not the expected before-image.")
    updated, local, sso, changed = apply_policy_in(
        conn, settings, roles, mode=body.mode, revision=body.expected_revision,
        actor=f"operator:{actor}",
    )
    if not changed:
        raise AuthOperatorError("The requested mode is already stored; no change was written.")
    return {
        "command": "policy",
        "before": {"login_policy": before.login_policy, "revision": before.revision},
        "after": {"login_policy": updated.login_policy, "revision": updated.revision},
        "actor": actor,
        "reason": body.reason,
        "local_ready": local,
        "sso_ready": sso,
    }


async def execute(command: str, body: AuthScope, *, config: ProductConfig | None = None) -> dict[str, Any]:
    config = verify_scope(config or load_product_config(), body)
    settings = config.legacy_settings()
    from app.authentication import PolicyError
    from app.user_roles import UserRoles

    store = _store(config, settings)
    try:
        roles = UserRoles(store, settings, initialize=False)
        with store.connect() as conn:
            if command == "status":
                return _status(conn, settings, roles)
            if not isinstance(body, AuthPolicyCommand):
                raise AuthOperatorError("A policy command requires the policy scope.")
            return _policy(conn, settings, roles, body)
    except PolicyError as error:
        raise AuthOperatorError(str(error)) from None
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["policy", "status"])
    arguments = parser.parse_args()
    model = AuthScope if arguments.command == "status" else AuthPolicyCommand
    try:
        raw = sys.stdin.buffer.read(16_385)
        if len(raw) > 16_384:
            raise AuthOperatorError("The sign-in policy command exceeds its bound.")
        body = model.model_validate_json(raw)
        result = asyncio.run(execute(arguments.command, body))
    except (ValidationError, ValueError, TypeError):
        parser.exit(2, "Invalid sign-in policy command; check the documented JSON fields.\n")
    except (AuthOperatorError, ProductConfigurationError, ProductDeploymentError) as error:
        parser.exit(1, str(error) + "\n")
    except Exception:  # noqa: BLE001 - transport errors may contain credential-bearing inputs
        parser.exit(1, "Sign-in policy operation did not settle; inspect status before retrying.\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
