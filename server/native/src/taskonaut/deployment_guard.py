"""Fresh-baseline maintenance fences for future release upgrades."""

from __future__ import annotations

import asyncio
import fcntl
import os
import re
import stat
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg
from psycopg import sql

from .deployment_config import InstallationError

if TYPE_CHECKING:
    from .product_drain import PausePin


def _parts(path: str) -> list[str]:
    value = Path(path)
    if not value.is_absolute() or any(part in {"", ".", ".."} for part in value.parts[1:]):
        raise InstallationError("The installation directory is unsafe.")
    return list(value.parts[1:])


def _directory(parts: list[str]) -> int:
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def installation_file_lock(directory: str):
    parent = _directory(_parts(directory))
    try:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise InstallationError("The installation directory must be private and owned by the operator.")
        descriptor = os.open(
            ".installation.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
            dir_fd=parent,
        )
        try:
            lock = os.fstat(descriptor)
            if (not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.geteuid()
                    or lock.st_mode & 0o077 or lock.st_nlink != 1):
                raise InstallationError("The installation lock is unsafe.")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InstallationError("Another installation operation is running.") from None
            yield
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


@asynccontextmanager
async def split_guard(
    values: dict, generation: int | None, fingerprint: str | None, *,
    inspect_installed: bool = False, expected_version: str | None = None,
):
    """Hold the product owner lock and the exact recorded maintenance pause."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from .postgres import create_engine
    from .product_drain import ProductDrainService

    if type(generation) is not int or generation < 0 or not isinstance(fingerprint, str) or not re.fullmatch(
        r"[0-9a-f]{64}", fingerprint,
    ):
        raise InstallationError("An initialized split installation requires its exact pause pins.")
    native_schema = values["TASKONAUT_NATIVE_SCHEMA"]
    if (not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", native_schema)
            or native_schema in {values["TASKONAUT_DATABASE_SCHEMA"], "public", "information_schema"}
            or native_schema.startswith("pg_")):
        raise InstallationError("The native schema is not a valid separate installation schema.")
    async with await psycopg.AsyncConnection.connect(
        values["TASKONAUT_DATABASE_URL"], connect_timeout=5, client_encoding="UTF8",
    ) as connection:
        await connection.execute("SET LOCAL statement_timeout = '5s'")
        await connection.execute("SET LOCAL lock_timeout = '5s'")
        cursor = await connection.execute(
            "SELECT pg_try_advisory_xact_lock(726940,%s::regnamespace::oid::int)",
            (values["TASKONAUT_DATABASE_SCHEMA"],),
        )
        if await cursor.fetchone() != (True,):
            raise InstallationError("A runtime still owns the product schema.")
        version = None
        if inspect_installed:
            from .product_schema import PRODUCT_SCHEMA_VERSION, RECEIPTS

            cursor = await connection.execute(sql.SQL("SELECT version FROM {}.{}").format(
                sql.Identifier(native_schema), sql.Identifier(RECEIPTS)))
            versions = {row[0] for row in await cursor.fetchall()}
            if versions != {PRODUCT_SCHEMA_VERSION}:
                raise InstallationError("The native schema version inventory is unsupported.")
            version = PRODUCT_SCHEMA_VERSION
            if expected_version is not None and expected_version != version:
                raise InstallationError("The native schema does not match the protected installation receipt.")
        cursor = await connection.execute(sql.SQL(
            "SELECT generation,paused,request_fingerprint,request_key FROM {}.{} WHERE id=1 FOR SHARE"
        ).format(sql.Identifier(native_schema), sql.Identifier("taskonaut_product_drain_state")))
        row = await cursor.fetchone()
        if row is None or tuple(row[:3]) != (generation, True, fingerprint):
            raise InstallationError("The pinned maintenance pause changed.")
        request_key = row[3]
        engine = create_engine(values["TASKONAUT_DATABASE_URL"], connect_args={"server_settings": {
            "search_path": f'"{native_schema}",pg_catalog',
            "statement_timeout": "5000", "lock_timeout": "5000",
        }}, pool_size=1, max_overflow=0)
        try:
            if inspect_installed:
                from .product_schema import PRODUCT_SCHEMA_VERSION, _verify, application_metadata

                metadata = application_metadata(native_schema)
                async with engine.connect() as check:
                    await _verify(check, native_schema, metadata, version=PRODUCT_SCHEMA_VERSION)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            service = ProductDrainService(
                sessions=lambda: sessions, authority=lambda: None,
                native_schema=native_schema, task_queue=values["TASKONAUT_NATIVE_TASK_QUEUE"],
            )
            async with asyncio.timeout(15):
                status = await service.status()
            if (status["state"] != "drained" or status["workers"] or status["generation"] != generation
                    or status["request_fingerprint"] != fingerprint or not status["paused"]):
                raise InstallationError("The pinned maintenance pause is not drained or has live workers.")
            require_upgrade_work_settled(status, request_key)
            yield version
        finally:
            await engine.dispose()


def require_upgrade_work_settled(status: dict, request_key: object) -> None:
    """A legacy unprefixed upgrade pause may report drained with parked or queued work."""
    from .product_drain import PLANNED_PREFIX

    if isinstance(request_key, str) and request_key.startswith(PLANNED_PREFIX):
        return
    counts = status.get("counts")
    if (
        not isinstance(counts, dict)
        or counts.get("unfinished", 1) != 0
        or counts.get("effects", 1) != 0
        or counts.get("requests", 1) != 0
    ):
        raise InstallationError(
            "The legacy maintenance pause still contains unfinished work; finish it with the original image before upgrading."
        )


def recorded_upgrade_pause(state: dict, values: dict, *, resuming: bool = False) -> PausePin:
    """Bind pre-migration observation to the persisted upgrade and worker intent."""
    if values.get("TASKONAUT_PRODUCT_MODE") != "existing":
        raise InstallationError("A predecessor upgrade requires the split installation.")
    upgrade = state.get("upgrade")
    if (state.get("phase") != "upgrading" or not isinstance(upgrade, dict)
            or upgrade.get("phase") != ("migrating" if resuming else "drained")
            or upgrade.get("source") != state.get("revision")
            or not isinstance(state.get("revision"), str) or not re.fullmatch(r"[0-9a-f]{40}", state["revision"])
            or not isinstance(upgrade.get("target"), str) or not re.fullmatch(r"[0-9a-f]{40}", upgrade["target"])
            or upgrade["target"] == state["revision"] or upgrade["target"] != values["TASKONAUT_BUILD_SHA"]
            or type(upgrade.get("generation")) is not int or not isinstance(upgrade.get("drain_command"), dict)):
        raise InstallationError("The original state does not contain the recorded drained upgrade.")
    return pause_pin_from_intent(upgrade["drain_command"], upgrade["generation"], values)


def pause_pin_from_intent(command: dict, generation: int, values: dict) -> PausePin:
    from .product_drain import PausePin, request_fingerprint
    from .product_drain_cli import DrainCommand

    intent = DrainCommand.model_validate(command).model_dump(exclude_none=True)
    worker = intent.get("expected_worker")
    if (not isinstance(worker, dict) or type(intent.get("expected_generation")) is not int
            or not isinstance(intent.get("request_key"), str)
            or intent.get("native_schema") != values["TASKONAUT_NATIVE_SCHEMA"]
            or intent.get("task_queue") != values["TASKONAUT_NATIVE_TASK_QUEUE"]
            or intent["expected_generation"] + 1 != generation):
        raise InstallationError("The recorded drain command does not match the installation.")
    fingerprint = request_fingerprint(
        paused=True, expected_generation=intent["expected_generation"],
        request_key=intent["request_key"], owner_pid=worker["pid"], owner_started=worker["backend_start"],
        source_policy=worker["source_policy"], worker_policy=worker["worker_policy"],
        native_schema=intent["native_schema"], task_queue=intent["task_queue"],
    )
    return PausePin(generation, fingerprint, intent["native_schema"], intent["task_queue"])
