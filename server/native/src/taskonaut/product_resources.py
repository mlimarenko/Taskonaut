"""Reuse product services without importing or starting an old agent runtime."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncEngine

from .postgres import create_engine
from .product_files import ProductFilesAdapter
from .product_history import ProductHistoryAdapter
from .product_identity import ProductIdentityAdapter

if TYPE_CHECKING:
    from app.config import Settings as ProductSettings

    from .product_role_authority import ProductRoleAuthority


class _StoreProxy:
    """Bind existing route services before startup without opening a database."""

    schema_updates = False

    def __init__(self, resources: ProductResources):
        self.resources = resources

    def __getattr__(self, name: str) -> Any:
        if self.resources.store is None:
            raise RuntimeError("Product resources have not started.")
        return getattr(self.resources.store, name)


async def local_admin_ready(settings: Any, store: Any, identity: ProductIdentityAdapter) -> bool:
    if not settings.workspace_password:
        return False

    def source_ready() -> bool:
        with store.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?", ("shared:password:admin",)).fetchone()
            return row is None or (row["kind"] == "shared" and identity.source_user_enabled(dict(row)))

    return await asyncio.to_thread(source_ready) and (await identity._native_controls("shared:password:admin"))[0]


async def oidc_admin_ready(store: Any, roles: Any, identity: ProductIdentityAdapter) -> bool:
    def candidates() -> list[str | None]:
        result = []
        with store.connect() as conn:
            for email in roles.admins_in(conn):
                users = conn.execute(
                    "SELECT * FROM users WHERE kind IN ('google','cloudflare','oidc') AND email=?", (email,),
                ).fetchall()
                binding = conn.execute(
                    "SELECT * FROM external_identities WHERE issuer=? AND email=?",
                    (roles.settings.oidc_issuer, email),
                ).fetchone()
                if not users and not binding:
                    result.append(None)  # The normal callback can enroll a new account.
                elif binding:
                    for user in users:
                        row = dict(user)
                        if (row['id'] == binding['user_id'] and binding['subject']
                                and identity.source_user_enabled(row)):
                            result.append(row['id'])
        return result

    for user_id in await asyncio.to_thread(candidates):
        if user_id is None or (await identity._native_controls(user_id))[0]:
            return True
    return False


async def require_oidc_admin(store: Any, roles: Any, identity: ProductIdentityAdapter) -> None:
    if not await oidc_admin_ready(store, roles, identity):
        raise ValueError("SSO-only sign-in requires an eligible organization administrator with usable identity access.")


class ProductResources:
    def __init__(self, settings: ProductSettings, native_engine: AsyncEngine):
        if not settings.taskonaut_database_url:
            raise ValueError("Existing-product execution requires the canonical PostgreSQL database.")
        self.settings, self.native_engine = settings, native_engine
        url = settings.taskonaut_database_url
        self.engine = create_engine(
            "postgresql+asyncpg://" + url.split("://", 1)[1],
            pool_pre_ping=True,
            pool_size=settings.taskonaut_database_pool_size, max_overflow=0, pool_timeout=10,
            connect_args={"server_settings": {"statement_timeout": "5000"}},
        )
        from app.blob_storage import ObjectStorage
        from app.oidc import OIDCSignIn
        from app.security import Security
        from app.user_roles import UserRoles

        self.store: Any = None
        self.authority: ProductRoleAuthority | None = None
        self.objects = ObjectStorage(settings)
        self.store_proxy = _StoreProxy(self)
        self.roles = UserRoles(self.store_proxy, settings)
        self.security = Security(settings, self.roles)
        self.oidc = OIDCSignIn(settings, self.security, self.store_proxy)
        self.identity = ProductIdentityAdapter(
            settings, self.engine, native_engine=self.native_engine,
            allow_shared_identities=True, oidc=self.oidc,
        )
        self.history = ProductHistoryAdapter(
            self.identity, self.engine, schema=settings.taskonaut_database_schema,
        )
        self.files = ProductFilesAdapter(self.history, objects=self.objects)

    async def start(self, *, serving: bool = True) -> None:
        # The existing data/auth helpers have no dependency on the execution
        # engines. Verify mode prevents Store from initializing or migrating the
        # product schema; canonical auth writes still use its existing locks.
        from app.db import Store
        from app.db import database as source_io

        settings = self.settings
        def construct() -> None:
            # Assign inside the drained operation: cancellation after allocation
            # must leave the owner/pool reachable by Runtime.start's cleanup.
            self.store = Store(
                settings.data_dir, settings.agent_model,
                object_storage=self.objects, database_url=settings.taskonaut_database_url,
                database_schema=settings.taskonaut_database_schema, schema_mode="verify",
                database_pool_size=settings.taskonaut_database_pool_size if serving else 1,
                application_instance=serving and settings.taskonaut_runtime_role != "standalone",
                runtime_role=settings.taskonaut_runtime_role, runtime_settings=settings,
            )
        await source_io(construct)
        def check_authority():
            from app.authentication import policy_in, readiness_in, supported_modes

            with self.store.connect() as conn:
                conn.begin_authority()
                policy = policy_in(conn)
                local, sso = readiness_in(conn, settings, self.roles)
                if policy.login_policy not in supported_modes(settings, local, sso):
                    raise ValueError('Saved authentication policy has no usable administrator.')

        await source_io(check_authority)
        self.files.artifacts = self.store.artifacts

    async def admit_role(self) -> ProductRoleAuthority | None:
        """Publish/join the canonical contract only after both schemas verify."""
        if self.settings.taskonaut_runtime_role == "standalone":
            return None  # Explicit local preview; never a distributed deployment.
        if self.store is None:
            raise RuntimeError("Product resources have not started.")
        from app.db import database as source_io

        from .product_role_authority import ProductRoleAuthority
        await source_io(self.store.database.configure_runtime, self.settings)
        self.authority = await source_io(ProductRoleAuthority.from_source, self.store.database)
        return self.authority

    async def close(self) -> None:
        try:
            if self.store is not None:
                from app.db import database as source_io
                await source_io(self.store.close)
                self.store = None
        finally:
            await self.engine.dispose()
