"""Keep libpq URI options intact when SQLAlchemy opens an asyncpg connection."""

from __future__ import annotations

from typing import Any

import asyncpg
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def asyncpg_dsn(url: str | URL) -> tuple[str, dict[str, Any]]:
    """Return an asyncpg DSN and the translated libpq socket host option."""
    parsed = make_url(url)
    query = dict(parsed.query)
    socket_host = query.pop("host", None)
    if not isinstance(socket_host, str) or not socket_host.startswith("/"):
        # Preserve ordinary TCP DSNs, including repeated hosts and their ports.
        return parsed.set(drivername="postgresql").render_as_string(hide_password=False), {}
    query_port = query.pop("port", None)
    if isinstance(query_port, (list, tuple)):
        query_port = query_port[-1] if query_port else None
    dsn = parsed.set(drivername="postgresql", query=query).render_as_string(hide_password=False)
    options: dict[str, Any] = {"host": socket_host}
    effective_port = query_port if isinstance(query_port, str) else parsed.port
    if effective_port:
        options["port"] = int(effective_port)
    return dsn, options


def create_engine(url: str | URL, **options: Any) -> AsyncEngine:
    parsed = make_url(url)
    if parsed.drivername not in {"postgres", "postgresql", "postgresql+asyncpg"}:
        return create_async_engine(url, **options)
    # asyncpg does not interpret the libpq ?host=<unix-socket-dir> option.
    # Translate it for the connection only, while keeping the original endpoint
    # in the engine URL so later engines rebuilt from it stay socket-aware.
    dsn, socket_options = asyncpg_dsn(url)
    connect_args = options.pop("connect_args", {})
    for key, value in socket_options.items():
        connect_args.setdefault(key, value)

    async def connect() -> asyncpg.Connection:
        return await asyncpg.connect(dsn, **connect_args)

    return create_async_engine(
        parsed.set(drivername="postgresql+asyncpg"), async_creator=connect, **options,
    )
