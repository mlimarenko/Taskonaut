"""Deployment admission checks, using the existing product schema contract.

This is not a release controller. Production core transitions require the
existing maintenance/release workflow, provisioned schemas and role fences.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module, metadata

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .product_config import ProductConfig, Role

RUNTIME_DISTRIBUTIONS = frozenset({"pydantic-ai", "pydantic-ai-harness", "openai"})


class ProductDeploymentError(RuntimeError):
    """A safe startup error without credentials or provider response bodies."""


@dataclass(frozen=True)
class RolePlan:
    role: Role
    serve_api: bool
    run_dispatcher: bool
    run_worker: bool
    blockers: tuple[str, ...] = ()


def build_role_plan(config: ProductConfig) -> RolePlan:
    """Describe reviewed ownership; schema/owner/drain checks still run at startup."""
    role = config.role
    blockers: tuple[str, ...] = ()
    if role not in {"api", "coordinator", "broker", "worker", "standalone"}:
        blockers = ("The native runtime role is not supported.",)
    elif config.product_mode == "existing":
        if role == "standalone" and not config.local_rehearsal:
            blockers = ("Existing product startup requires an explicit API/coordinator/broker/worker role.",)
    elif config.product_mode != "standalone" or role != "standalone":
        blockers = ("Standalone startup cannot own a distributed product role.",)
    return RolePlan(
        # Each distributed role has an HTTP health listener. ProductRoleMiddleware
        # limits business routes to the role that actually owns them.
        role=role, serve_api=True,
        run_dispatcher=role in {"coordinator", "standalone"},
        run_worker=role == "worker" or role == "standalone",
        blockers=blockers,
    )


def require_startable(config: ProductConfig) -> RolePlan:
    plan = build_role_plan(config)
    if plan.blockers:
        raise ProductDeploymentError(" ".join(plan.blockers))
    return plan


def check_runtime_dependencies() -> dict[str, str]:
    """Check the shared runtime lock, without importing any old agent engine."""
    def one(name: str):
        matches = list(metadata.distributions(name=name))
        if len(matches) != 1:
            raise ProductDeploymentError("Install exactly one copy of each required Taskonaut distribution.")
        return matches[0]

    pins: dict[str, str] = {}
    try:
        requirements = one("taskonaut-pydantic").requires
        if requirements is None:
            raise ValueError
        for raw in requirements:
            requirement = Requirement(raw)
            name = canonicalize_name(requirement.name)
            if name not in RUNTIME_DISTRIBUTIONS:
                continue
            specifiers = list(requirement.specifier)
            if (name in pins or requirement.marker is not None or requirement.url is not None
                    or len(specifiers) != 1 or specifiers[0].operator != "=="
                    or "*" in specifiers[0].version):
                raise ValueError
            Version(specifiers[0].version)
            pins[name] = specifiers[0].version
        if set(pins) != RUNTIME_DISTRIBUTIONS:
            raise ValueError
    except (InvalidRequirement, InvalidVersion, TypeError, ValueError):
        raise ProductDeploymentError("The Taskonaut package lacks unambiguous exact runtime requirements.") from None
    installed: dict[str, str] = {}
    for name, expected in sorted(pins.items()):
        actual = one(name).version
        if actual != expected:
            raise ProductDeploymentError(f"The native runtime requires locked {name}=={expected}.")
        installed[name] = actual
    if list(metadata.distributions(name="openai-agents")):
        raise ProductDeploymentError("Retired agent SDKs cannot be installed in the Taskonaut runtime.")
    try:
        for name in (
            "jwt", "psycopg", "psycopg_pool", "app.config", "app.security",
            "app.db", "app.blob_storage", "app.oidc",
        ):
            import_module(name)
    except ImportError:
        raise ProductDeploymentError("Install the complete Taskonaut package, including its product services.") from None
    return installed


def verify_product_schema(config: ProductConfig) -> dict[str, int]:
    """Bounded, read-only check of the original product migration receipts."""
    if config.product_mode != "existing":
        raise ProductDeploymentError("Product schema verification requires existing mode.")
    import psycopg
    from app.database import DatabaseError
    from app.schema_migrations import prepare_schema, schema_support

    try:
        with psycopg.connect(config.database_url, connect_timeout=5) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            prepare_schema(connection, config.product_schema, "verify")
            if config.legacy_settings().taskonaut_worker_adoption_bridge:
                from .worker_adoption import verify_bridge_before_runtime
                verify_bridge_before_runtime(config, connection)
            return schema_support()
    except (psycopg.Error, DatabaseError, ValueError):
        raise ProductDeploymentError(
            "Product schema verification failed; use the existing reviewed migration/preflight procedure."
        ) from None


async def verify_prepared_source(connection, preparation, *, source_schema: str, native_schema: str) -> None:
    """Admit only the live source owner of this exact offline preparation."""
    from app.database import DatabaseError, identifier
    from app.schema_migrations import SCHEMA_REVISION, require_prepared_source, schema_digest
    from sqlalchemy import text

    try:
        descriptor = require_prepared_source(preparation)
    except DatabaseError:
        raise ProductDeploymentError("Source preparation is not live.") from None
    if (descriptor.source_schema != source_schema or descriptor.native_schema != native_schema
            or descriptor.revision != SCHEMA_REVISION or descriptor.digest != schema_digest(SCHEMA_REVISION)
            or preparation.store.database.owner_pid != descriptor.owner_pid
            or preparation.store.database.owner.closed or preparation.store.database.owner.broken):
        raise ProductDeploymentError("Source preparation identity changed.")
    state = await connection.execute(text(f'SELECT revision,dirty FROM {identifier(source_schema)}.schema_state WHERE id=1'))
    if state.one_or_none() != (SCHEMA_REVISION, 1):
        raise ProductDeploymentError("Source preparation is not dirty at the target revision.")
    owner = await connection.scalar(text('''SELECT EXISTS (
        SELECT 1 FROM pg_stat_activity a JOIN pg_locks l ON l.pid=a.pid
        JOIN pg_database d ON d.oid=a.datid
        WHERE d.datname=current_database() AND d.oid=:database_oid AND a.pid=:pid
          AND a.backend_start=:started AND l.locktype='advisory' AND l.database=d.oid
          AND l.classid=726940 AND l.objid=CAST(CAST(:source AS regnamespace) AS oid)
          AND l.objsubid=2 AND l.mode='ExclusiveLock' AND l.granted)'''), {
        'database_oid': descriptor.database_oid, 'pid': descriptor.owner_pid,
        'started': descriptor.backend_start, 'source': source_schema,
    })
    if owner is not True:
        raise ProductDeploymentError("Source preparation owner is no longer exclusive.")


def candidate_role_fingerprint(config: ProductConfig) -> str:
    """Use the same core-aware contract as canonical role admission/release probes."""
    if config.product_mode != "existing":
        raise ProductDeploymentError("A product role contract requires existing mode.")
    from app.runtime_compatibility import api_fingerprint, background_fingerprint

    source = config.legacy_settings()
    return api_fingerprint(source) if config.role == "api" else background_fingerprint(source, config.role)
