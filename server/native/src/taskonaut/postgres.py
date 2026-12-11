"""Keep libpq URI options intact when SQLAlchemy opens an asyncpg connection."""

from __future__ import annotations

import time
from typing import Any

import asyncpg
from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection

from .telemetry import history_database_timing


class HistoryTimedPool(AsyncAdaptedQueuePool):
    def connect(self) -> PoolProxiedConnection:
        timing = history_database_timing.get()
        if timing is None:
            return super().connect()
        started = time.perf_counter_ns()
        try:
            return super().connect()
        finally:
            timing.acquire_count += 1
            timing.acquire_ns += time.perf_counter_ns() - started


def _time_history_statements(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def start(_conn, _cursor, _statement, _parameters, execution, _many):
        if (timing := history_database_timing.get()) is not None:
            timing.statement_started(execution)

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def finish(_conn, _cursor, _statement, _parameters, execution, _many):
        if (timing := history_database_timing.get()) is not None:
            timing.statement_finished(execution)

    @event.listens_for(engine.sync_engine, "handle_error")
    def fail(exception):
        if (timing := history_database_timing.get()) is not None:
            timing.statement_finished(exception.execution_context)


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

    if "pool" not in options:
        options.setdefault("poolclass", HistoryTimedPool)
    engine = create_async_engine(
        parsed.set(drivername="postgresql+asyncpg"), async_creator=connect, **options,
    )
    _time_history_statements(engine)
    return engine
