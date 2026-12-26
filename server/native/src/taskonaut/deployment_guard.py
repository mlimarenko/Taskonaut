"""Fresh-baseline maintenance fences for future release upgrades."""

import asyncio
import fcntl
import os
import re
import stat
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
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


@asynccontextmanager
async def compatible_owners(
    values: dict, owners: dict[str, str], worker: dict, *, expected: list[dict] | None = None,
    pin: PausePin | None = None,
):
    """Allow only the four observed, mutually compatible owners during a no-DDL switch."""
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from .postgres import create_engine
    from .product_config import load_product_config
    from .product_deployment import candidate_role_fingerprint
    from .product_drain import PLANNED_PREFIX, ProductDrainError, ProductDrainService
    from .product_drain_cli import ExpectedWorker
    from .product_role_authority import ProductOwnershipLost, observe_main_owners
    from .runtime_verification_contracts import NativeRoleOwner

    roles = ("api", "broker", "coordinator", "worker")
    if (set(owners) != set(roles)
            or any(not isinstance(pid, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", pid)
                   or int(pid) > 2147483647 for pid in owners.values())
            or len(set(owners.values())) != len(roles)):
        raise InstallationError("Four distinct native role owners are required.")
    try:
        identity = ExpectedWorker.model_validate(worker)
        worker_start = datetime.fromisoformat(identity.backend_start)
        configs = {role: load_product_config({**values, "TASKONAUT_RUNTIME_ROLE": role}) for role in roles}
        fingerprints = {role: candidate_role_fingerprint(config) for role, config in configs.items()}
    except (ValueError, RuntimeError):
        raise InstallationError("The candidate runtime contract is invalid.") from None
    config = configs["worker"]
    schema, native = config.product_schema, config.native_schema
    if (not schema or not native or config.product_mode != "existing" or worker_start.tzinfo is None
            or int(owners["worker"]) != identity.pid or fingerprints["worker"] != identity.worker_policy
            or any(cfg.role != role for role, cfg in configs.items())):
        raise InstallationError("The candidate does not match the installed worker contract.")
    if pin is not None and (pin.native_schema != native or pin.task_queue != config.native_task_queue
                            or type(pin.generation) is not int or pin.generation < 1
                            or not re.fullmatch(r"[0-9a-f]{64}", pin.fingerprint)):
        raise InstallationError("The pinned maintenance scope changed.")

    async def observe(connection):
        async with AsyncSession(bind=connection, expire_on_commit=False) as session:
            await session.execute(text("SELECT pg_stat_clear_snapshot()"))
            starts = dict((await session.execute(text(
                "SELECT pid, backend_start FROM pg_stat_activity WHERE pid = ANY(CAST(:pids AS int[]))"
            ), {"pids": [int(pid) for pid in owners.values()]})).all())
            if len(starts) != len(roles) or starts.get(identity.pid) != worker_start:
                raise InstallationError("The serving process identities changed.")
            observed = [NativeRoleOwner(
                role=role, pid=int(owners[role]), backend_start=starts[int(owners[role])].isoformat(),
                source_policy=identity.source_policy, role_policy=fingerprints[role],
            ) for role in roles]
            await observe_main_owners(session, schema, observed, final=True)
            live = await ProductDrainService._live_workers(session)
            if (len(live) != 1 or live[0].requested_drain or live[0].owner_pid != identity.pid
                    or datetime.fromisoformat(live[0].owner_started) != worker_start
                    or live[0].source_policy != identity.source_policy or live[0].worker_policy != identity.worker_policy):
                raise InstallationError("The registered worker changed during the compatible upgrade.")
            if pin is not None:
                service = ProductDrainService(sessions=lambda: async_sessionmaker(connection), authority=lambda: None,
                                              native_schema=native, task_queue=config.native_task_queue)
                status = await service.observe_locked(connection, pin, allow_workers=True)
                if (not status["request_key"].startswith(PLANNED_PREFIX)
                        or status["requester"] != {"pid": identity.pid, "backend_start": identity.backend_start}
                        or status["source_policy"] != identity.source_policy or any(status["counts"].values())):
                    raise InstallationError("The planned pause must be idle and owned by the original worker.")
            return [owner.model_dump(mode="json") for owner in observed]

    engine = create_engine(config.database_url, connect_args={"server_settings": {
        "search_path": f'"{native}",pg_catalog', "statement_timeout": "5000", "lock_timeout": "5000",
    }}, pool_size=1, max_overflow=0)
    try:
        async with engine.begin() as connection:
            # This observer is a subordinate connection, not a fifth serving process.
            await connection.execute(text("SELECT pg_advisory_xact_lock_shared(726948, pg_backend_pid())"))
            if not await connection.scalar(text(
                "SELECT pg_try_advisory_xact_lock_shared(726940, CAST(CAST(:schema AS regnamespace) AS oid)::int)"
            ), {"schema": schema}):
                raise InstallationError("An exclusive schema operation is active.")
            initial = await observe(connection)
            if expected is not None and initial != expected:
                raise InstallationError("The original serving processes were replaced.")

            async def confirm():
                # Publish only after this check, while the policy and pause rows are still locked.
                if await observe(connection) != initial:
                    raise InstallationError("A serving process changed during verification.")
                return initial

            yield confirm
    except (SQLAlchemyError, ProductOwnershipLost, ProductDrainError, ValueError, TimeoutError, OSError):
        raise InstallationError("Unable to verify the four live roles and their policies.") from None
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
