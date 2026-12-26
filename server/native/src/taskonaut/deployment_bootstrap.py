"""Explicit fresh-install schema preparation; no application or worker startup."""

import asyncio
import hmac
import json
from collections.abc import Mapping
from contextlib import asynccontextmanager

import psycopg
from psycopg import sql

from .deployment_checks import settings
from .deployment_config import InstallationError
from .postgres import create_engine


@asynccontextmanager
async def installation_lock(values: Mapping[str, str]):
    async with await psycopg.AsyncConnection.connect(
        values["TASKONAUT_DATABASE_URL"], connect_timeout=5, autocommit=True,
    ) as connection:
        cursor = await connection.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            ("taskonaut-install:" + values["TASKONAUT_NATIVE_DATABASE_SCHEMA"],),
        )
        row = await cursor.fetchone()
        if not row or not row[0]:
            raise InstallationError("Another installer owns this database namespace; wait for it to finish.")
        yield


def require_empty(values: Mapping[str, str]) -> None:
    schemas = [values["TASKONAUT_NATIVE_DATABASE_SCHEMA"]]
    if values["TASKONAUT_PRODUCT_MODE"] == "existing":
        schemas.append(values["TASKONAUT_DATABASE_SCHEMA"])
    with psycopg.connect(values["TASKONAUT_DATABASE_URL"], connect_timeout=5) as connection:
        for schema in schemas:
            populated = connection.execute(
                "SELECT 1 FROM pg_class WHERE relnamespace=to_regnamespace(%s) LIMIT 1", (schema,),
            ).fetchone()
            if populated:
                raise InstallationError(
                    "The target schema already contains data. Restore installation.json or use the reviewed migration procedure."
                )


def source_upgrade_state(values: Mapping[str, str]) -> str:
    """Admit only the exact source baseline receipt."""
    from app.schema_migrations import SCHEMA_REVISION

    from .product_config import load_product_config
    from .product_deployment import verify_product_schema

    config = load_product_config(values)
    with psycopg.connect(values["TASKONAUT_DATABASE_URL"], connect_timeout=5) as connection:
        row = connection.execute(sql.SQL("SELECT revision,dirty FROM {}.schema_state WHERE id=1").format(
            sql.Identifier(values["TASKONAUT_DATABASE_SCHEMA"]))).fetchone()
    if row != (SCHEMA_REVISION, 0):
        raise InstallationError("Source schema state is not the current baseline; fresh provisioning is required.")
    verify_product_schema(config)
    return "current"


async def provision(
    values: Mapping[str, str], *, fresh: bool, recovery: bool = False,
) -> dict:
    from .product_config import load_product_config
    from .product_start import provision_product_schemas

    if values["TASKONAUT_PRODUCT_MODE"] == "existing":
        schema = values["TASKONAUT_DATABASE_SCHEMA"]
        if fresh:
            def create_schema() -> None:
                with psycopg.connect(values["TASKONAUT_DATABASE_URL"], connect_timeout=5) as connection:
                    connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            await asyncio.to_thread(create_schema)
        config = load_product_config(values)
        assert config is not None
        return await provision_product_schemas(
            config, fresh=fresh, recovery=recovery,
            admin_login=values.get("TASKONAUT_ADMIN_LOGIN", ""),
            admin_password=values.get("TASKONAUT_ADMIN_PASSWORD", ""),
        )

    from .database import Database
    from .product_schema import provision_product_schema, verify_product_schema
    from .security import Security
    from .stores import NativeStores

    configured = settings(values)
    engine = create_engine(configured.sqlalchemy_url)
    stores = NativeStores(configured)
    try:
        revision = await provision_product_schema(engine, schema=configured.database_schema)
        await stores.start(provision=True)
        if fresh:
            bootstrap = configured.model_copy(update={"native_schema_mode": "bootstrap"})
            database = Database(bootstrap, Security(bootstrap.master_key))
            try:
                await database.start()
            finally:
                await database.close()
        await verify_product_schema(engine, schema=configured.database_schema)
        return {"native": {"app_schema": revision, "harness_schema": "provisioned"}}
    finally:
        await stores.close()
        await engine.dispose()


async def transfer_external_grants(db, settings, previous: Mapping[str, str]) -> None:
    """Re-sign only current external grants during the drained password cutover."""
    from fastapi import HTTPException
    from sqlalchemy import select

    from .models import Turn
    from .notification_models import NotificationDestination
    from .product_automation_context_models import ProductAutomationExecutionContext
    from .product_automation_models import ProductAutomationBinding
    from .product_automations import ProductAutomationService
    from .product_drain import TERMINAL_TURNS
    from .product_identity import ProductIdentityAdapter

    # A maintenance drain can park a turn with immutable external wait routes.
    if await db.scalar(select(Turn.id).where(Turn.status.not_in(TERMINAL_TURNS)).limit(1)) is not None:
        raise InstallationError(
            "Finish or cancel all unfinished turns, including parked graph waits, before changing sign-in."
        )

    class CutoverIdentity(ProductIdentityAdapter):
        def _authority_version(self, authority):
            key = "WORKSPACE_PASSWORD" if authority["role"] == "admin" else "WORKSPACE_MEMBER_PASSWORD"
            policy = {**authority["policy"], "password": previous.get(key, "")}
            self.before = super()._authority_version({**authority, "policy": policy})
            return super()._authority_version(authority)

    identity = CutoverIdentity(settings, (await db.connection()).engine)
    for model in (ProductAutomationBinding, NotificationDestination):
        query = select(model).with_for_update()
        if model is ProductAutomationBinding:
            query = query.where(model.state != "deleted")
        for row in (await db.scalars(query)).all():
            try:
                controls = await identity._native_controls(row.owner_id, db)
                actor = await identity._current(db, row.owner_id, controls)
            except HTTPException as error:
                if error.status_code != 401:
                    raise
                continue
            if actor.kind not in {"google", "cloudflare", "oidc", "machine"}:
                continue
            if not hmac.compare_digest(row.authority_version, identity.before):
                continue
            if isinstance(row, ProductAutomationBinding):
                saved = await db.get(ProductAutomationExecutionContext, (row.id, row.generation), with_for_update=True)
                if saved is not None:
                    fingerprint = ProductAutomationService._context_fingerprint
                    scope = row.id, row.generation, row.owner_id
                    selection = json.loads(saved.connection_ids), json.loads(saved.workspace_context)
                    if (saved.owner_id != row.owner_id or saved.authority_version != identity.before
                            or saved.fingerprint != fingerprint(*scope, identity.before, *selection)):
                        raise InstallationError("The saved automation authority is inconsistent.")
                    saved.fingerprint = fingerprint(*scope, actor.authority_version, *selection)
                    saved.authority_version = actor.authority_version
            row.authority_version = actor.authority_version


async def verify(values: Mapping[str, str], *, upgrade_harness: bool = False) -> dict:
    from .product_config import load_product_config
    from .product_start import prepare_native_schema

    if values["TASKONAUT_PRODUCT_MODE"] == "existing":
        config = load_product_config(values)
        assert config is not None
        return await prepare_native_schema(config, apply=False, upgrade_harness=upgrade_harness)
    from .product_schema import verify_product_schema
    from .stores import NativeStores

    configured = settings(values)
    engine = create_engine(configured.sqlalchemy_url)
    stores = NativeStores(configured)
    try:
        await verify_product_schema(engine, schema=configured.database_schema)
        await stores.start(upgrade=upgrade_harness)
        return {"app_schema": "verified", "harness_schema": "verified"}
    finally:
        await stores.close()
        await engine.dispose()
