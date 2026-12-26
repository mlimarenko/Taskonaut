"""Protected operator evidence ingress for native runtime acceptance."""

import hashlib
import hmac
import json
import os
import re
import stat
from contextlib import asynccontextmanager
from pathlib import Path

from .deployment_config import InstallationError, configuration, read_state


def read_pinned_bytes(path: str | Path, expected_sha256: str) -> bytes:
    """Read one private, pinned file without following path components."""
    error = "The operator evidence file is unavailable, unsafe or does not match its digest."
    try:
        path = Path(path)
        if not path.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise ValueError
        parts = path.parts[1:]
        if not parts or any(part in {".", ".."} for part in parts):
            raise ValueError
        directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
                metadata = os.fstat(directory)
                if metadata.st_uid not in (0, os.geteuid()):
                    raise ValueError
                if metadata.st_mode & 0o022 and not (
                    metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
                ):
                    raise ValueError
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                before = os.fstat(fd)
                if (not stat.S_ISREG(before.st_mode) or before.st_uid not in (0, os.geteuid())
                        or before.st_mode & 0o077 or before.st_nlink != 1 or before.st_size > 65536):
                    raise ValueError
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    content = handle.read(65537)
                after = os.fstat(fd)
                identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_nlink,
                                      s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                if (len(content) > 65536 or identity(before) != identity(after)
                        or not hmac.compare_digest(hashlib.sha256(content).hexdigest(), expected_sha256)):
                    raise ValueError
            finally:
                os.close(fd)
        finally:
            os.close(directory)
        return content
    except (OSError, ValueError, TypeError):
        raise InstallationError(error) from None


def parse_runtime_evidence(content: bytes) -> dict:
    try:
        if len(content) > 65536:
            raise ValueError

        def object_pairs(pairs: list[tuple[str, object]]) -> dict:
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result

        def reject_constant(_value: str) -> None:
            raise ValueError

        evidence = json.loads(content, object_pairs_hook=object_pairs, parse_constant=reject_constant)
        if not isinstance(evidence, dict):
            raise TypeError
        return evidence
    except (ValueError, TypeError, RecursionError):
        raise InstallationError("The operator evidence is not a valid bounded JSON object.") from None


def read_runtime_evidence(path: str | Path, expected_sha256: str) -> dict:
    return parse_runtime_evidence(read_pinned_bytes(path, expected_sha256))


@asynccontextmanager
async def _snapshot_session(runtime, db):
    if db is not None:
        yield db
    else:
        async with runtime.database.sessions.begin() as session:
            yield session


async def current_installation(runtime, expected, *, db=None, final=False) -> dict:
    """Observe operator-attested live owners and the native maintenance fence."""
    from .product_drain import ProductDrainService
    from .product_drain_models import ProductDrainState
    from .product_role_authority import ProductOwnershipLost, observe_main_owners

    error = "The current installation or native role authority is unavailable."
    environment = dict(os.environ)
    state = read_state(environment)
    if state is None:
        raise InstallationError(error)
    values = configuration(environment, state)
    config = runtime.product_config
    if (config is None or config.product_mode != "existing" or values["TASKONAUT_PRODUCT_MODE"] != "existing"
            or config.product_schema != values["TASKONAUT_DATABASE_SCHEMA"]
            or config.native_schema != values["TASKONAUT_NATIVE_SCHEMA"]
            or config.native_task_queue != values["TASKONAUT_NATIVE_TASK_QUEUE"]
            or config.database_url != values["TASKONAUT_DATABASE_URL"]
            or state["phase"] != "initialized" or state["revision"] != values["TASKONAUT_BUILD_SHA"]
            or state.get("activation_pending") or state.get("upgrade")):
        raise InstallationError(error)
    source = config.product_schema
    if not source or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", source):
        raise InstallationError(error)
    async with _snapshot_session(runtime, db) as session:
        # Maintenance requests take FOR UPDATE on this same row. The caller's
        # transaction retains this share lock through acceptance settlement.
        drain = await session.get(ProductDrainState, 1, with_for_update={"read": True}, populate_existing=True)
        if drain is None or drain.paused or type(drain.generation) is not int or drain.generation < 0:
            raise InstallationError(error)
        try:
            await observe_main_owners(session, source, expected, final=final)
        except ProductOwnershipLost:
            raise InstallationError(error) from None
        workers = await ProductDrainService._live_workers(session)
        roles = [owner.model_dump(mode="json") for owner in expected]
        worker_roles = [r for r in roles if r["role"] == "worker"]
        if len(workers) != 1 or len(worker_roles) != 1:
            raise InstallationError(error)
        worker = workers[0]
        expected_worker = worker_roles[0]
        if (worker.requested_drain or worker.owner_pid != expected_worker["pid"]
                or worker.owner_started != expected_worker["backend_start"]
                or worker.source_policy != expected_worker["source_policy"]
                or worker.worker_policy != expected_worker["role_policy"]):
            raise InstallationError(error)
        policies = {r["source_policy"] for r in roles}
        if len(policies) != 1 or read_state(environment) != state:
            raise InstallationError(error)
        return {"installation_id": values.get("TASKONAUT_INSTALLATION_ID", "taskonaut"),
                "revision": state["revision"], "generation": drain.generation,
                "source_policy": policies.pop(), "roles": sorted(roles, key=lambda r: (r["role"], r["pid"]))}
