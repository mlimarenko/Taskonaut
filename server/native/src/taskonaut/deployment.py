"""Install, check, and run the versioned Docker package."""

import argparse
import asyncio
import copy
import fcntl
import getpass
import hashlib
import json
import os
import re
import sys
import warnings
from contextlib import nullcontext
from itertools import pairwise
from uuid import UUID, uuid4

import asyncpg
import httpx
import psycopg
from sqlalchemy.exc import SQLAlchemyError
from temporalio.service import RPCError

from . import catalog_provisioning, deployment_bootstrap, deployment_checks
from .deployment_config import (
    InstallationError,
    configuration,
    new_state,
    preactivation_provisioning,
    read_state,
    standalone_lock,
    state_path,
    write_state,
)
from .security import valid_initial_administrator

MAINTENANCE_DRAIN_CHANGED = "The recorded maintenance drain changed; ingress remains closed."
INSTALLATION_STATE_CHANGED = "The installation state changed."
INITIALIZATION_SERVICE_FIRST = "Run the initialization service first."

def read_recovery_password(password_stdin: bool) -> str:
    """Read a new administrator password without echo or a terminal fallback."""
    if password_stdin:
        if sys.stdin.isatty():
            raise InstallationError(
                "--password-stdin requires redirected standard input; do not type the password in a terminal."
            )
        value = sys.stdin.readline(4098)
        if not value:
            raise InstallationError("Password input is empty.")
        value = value.removesuffix("\n").removesuffix("\r")
    else:
        if not sys.stdin.isatty():
            raise InstallationError("Use --password-stdin for redirected password input.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                value = getpass.getpass("New administrator password: ")
        except (getpass.GetPassWarning, EOFError, OSError):
            raise InstallationError("Hidden password input is unavailable; use --password-stdin.") from None
    if not value or len(value) > 4096:
        raise InstallationError("Password input is empty or too long.")
    if len(value) < 16:
        raise InstallationError("Use an administrator password of at least 16 characters.")
    return value


async def initialize(environment: dict[str, str]) -> dict:
    state = read_state(environment)
    with preactivation_provisioning():
        values = configuration(environment, state)
        async with deployment_bootstrap.installation_lock(values):
            return await initialize_locked(environment, state, values)


async def initialize_locked(environment: dict[str, str], state: dict | None, values: dict[str, str]) -> dict:
    if state is not None:
        if state["phase"] != "initialized":
            raise InstallationError("An earlier setup or upgrade is incomplete; inspect its state before recovery.")
        if state["revision"] != values["TASKONAUT_BUILD_SHA"]:
            raise InstallationError("The image revision changed; use the maintenance upgrade procedure.")
        catalog = await catalog_provisioning.materialize(state, deployment_checks.settings(values))
        await deployment_checks.check(values, catalog=catalog)
        await deployment_bootstrap.verify(values)
        write_state(environment, state)
        return {"installation": "verified", "revision": state["revision"], "model_execution": "not_checked"}
    validate_initial_administrator(values)
    await asyncio.to_thread(deployment_bootstrap.require_empty, values)
    if values["TASKONAUT_PRODUCT_MODE"] == "existing":
        ingress(environment, ready=False)
    state = new_state(environment, values)
    values = configuration(environment, state)
    catalog = await catalog_provisioning.materialize(state, deployment_checks.settings(values))
    await deployment_checks.check(values, catalog=catalog)
    write_state(environment, state)
    try:
        schemas = await deployment_bootstrap.provision(values, fresh=True)
    except BaseException:
        state["phase"] = "failed"
        write_state(environment, state)
        raise
    state.update(phase="initialized", schemas=schemas)
    if values["TASKONAUT_PRODUCT_MODE"] == "standalone":
        state["activation_pending"] = False
    write_state(environment, state)
    return {"installation": "initialized", "revision": state["revision"], "model_execution": "not_checked"}


def validate_initial_administrator(values: dict[str, str]) -> None:
    login = values.get("TASKONAUT_ADMIN_LOGIN", "")
    password = values.get("TASKONAUT_ADMIN_PASSWORD", "")
    if not login and not password and values["TASKONAUT_PRODUCT_MODE"] == "existing":
        return
    if not valid_initial_administrator(login, password):
        raise InstallationError("Provide TASKONAUT_ADMIN_LOGIN and a password of 16–4096 characters for the initial administrator.")


def control_intent(values: dict[str, str], status: dict, request_key: str) -> dict:
    from .product_drain_cli import DrainCommand, ExpectedWorker

    if len(status["workers"]) != 1:
        raise InstallationError("Maintenance requires exactly one live, registered worker.")
    worker = {key: value for key, value in status["workers"][0].items() if key != "maintenance_drain"}
    return DrainCommand(
        core="pydantic-v1", native_schema=values["TASKONAUT_NATIVE_SCHEMA"],
        task_queue=values["TASKONAUT_NATIVE_TASK_QUEUE"], expected_generation=status["generation"],
        expected_worker=ExpectedWorker.model_validate(worker), request_key=request_key,
    ).model_dump(exclude_none=True)


async def control(
    values: dict[str, str], command: str, *, request_key: str | None = None, intent: dict | None = None,
) -> dict:
    from .product_drain_cli import DrainCommand, execute

    if values["TASKONAUT_PRODUCT_MODE"] != "existing":
        raise InstallationError("Coordinated maintenance commands require the split deployment.")
    os.environ.update(values)
    body = DrainCommand(
        core="pydantic-v1", native_schema=values["TASKONAUT_NATIVE_SCHEMA"],
        task_queue=values["TASKONAUT_NATIVE_TASK_QUEUE"],
    )
    if intent is not None:
        recorded = DrainCommand.model_validate(intent)
        if (recorded.native_schema, recorded.task_queue) != (body.native_schema, body.task_queue):
            raise InstallationError("The recorded maintenance scope changed.")
        return await execute(command, recorded)
    status = await execute("status", body)
    if command == "status":
        return status
    return await execute(command, DrainCommand.model_validate(control_intent(values, status, request_key or uuid4().hex)))


def confirms(status: dict, intent: dict, *, paused: bool) -> bool:
    worker = intent["expected_worker"]
    return (
        all(status.get(name) == intent[name] for name in ("protocol", "core", "native_schema", "task_queue", "request_key"))
        and status.get("generation") == intent["expected_generation"] + 1
        and status.get("paused") is paused
        and status.get("requester") == {"pid": worker["pid"], "backend_start": worker["backend_start"]}
        and status.get("source_policy") == worker["source_policy"]
    )


async def reconcile_control(values: dict[str, str], command: str, intent: dict, *, drain: dict | None = None) -> dict:
    """Inspect a lost acknowledgement before repeating the original fenced command."""
    status = await control(values, "status")
    paused = command == "request"
    if confirms(status, intent, paused=paused):
        return status
    if drain is not None:
        from .deployment_guard import pause_pin_from_intent

        pin = pause_pin_from_intent(drain, intent["expected_generation"], values)
        if not confirms(status, drain, paused=True) or status["request_fingerprint"] != pin.fingerprint:
            raise InstallationError(MAINTENANCE_DRAIN_CHANGED)
    workers = [{key: value for key, value in worker.items() if key != "maintenance_drain"}
               for worker in status["workers"]]
    if (
        status["generation"] != intent["expected_generation"] or status["paused"] is paused
        or workers != [intent["expected_worker"]]
        or not paused and status["state"] != "drained"
    ):
        raise InstallationError("The maintenance generation or worker changed; inspect the recorded operation.")
    receipt = await control(values, command, intent=intent)
    if not confirms(receipt, intent, paused=paused):
        raise InstallationError("The worker did not confirm the recorded maintenance operation; ingress remains closed.")
    return receipt


async def health(values: dict[str, str], *, expected_revision: str | None = None) -> dict[str, str]:
    identities = {}
    async with httpx.AsyncClient(timeout=10) as client:
        for role in ("coordinator", "broker", "worker", "api"):
            response = await client.get(
                f"http://{role}:8787/health", headers={"Host": httpx.URL(values["TASKONAUT_PUBLIC_URL"]).netloc.decode()},
            )
            response.raise_for_status()
            if (
                response.headers.get("X-Taskonaut-Core") != "pydantic-v1"
                or response.headers.get("X-Taskonaut-Role") != role
                or response.headers.get("X-Taskonaut-Build") != (expected_revision or values["TASKONAUT_BUILD_SHA"])
                or not response.headers.get("X-Taskonaut-Owner")
            ):
                raise InstallationError("A running role has a different release or runtime identity.")
            identities[role] = response.headers
        headers = {"Cache-Control": "no-cache"}
        if values.get("CLOUDFLARE_ACCESS_CLIENT_ID"):
            headers.update({
                "CF-Access-Client-Id": values["CLOUDFLARE_ACCESS_CLIENT_ID"],
                "CF-Access-Client-Secret": values.get("CLOUDFLARE_ACCESS_CLIENT_SECRET", ""),
            })
        try:
            response = await client.get(values["TASKONAUT_PUBLIC_URL"] + "/broker/health", headers=headers)
            response.raise_for_status()
        except httpx.HTTPError:
            raise InstallationError("The public broker route is unavailable; execution was not resumed.") from None
        if any(response.headers.get(name) != identities["broker"].get(name) for name in (
            "X-Taskonaut-Core", "X-Taskonaut-Role", "X-Taskonaut-Build", "X-Taskonaut-Owner",
        )):
            raise InstallationError("The public broker route does not reach the verified broker owner.")
    return {role: headers["X-Taskonaut-Owner"] for role, headers in identities.items()}


def ingress(environment: dict[str, str], *, ready: bool, history: bool = False) -> None:
    """Keep the conversation route available on both sides of the admission switch."""
    directory = state_path(environment).parent / "ingress"
    directory.mkdir(exist_ok=True, mode=0o755)
    os.chmod(directory, 0o755)
    marker = directory / "ready"
    reads = directory / "history"
    if ready:
        marker.touch(mode=0o644)
        reads.unlink(missing_ok=True)
    else:
        if history:
            reads.touch(mode=0o644)
        else:
            reads.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)


def require_history_ingress(environment: dict[str, str]) -> None:
    directory = state_path(environment).parent / "ingress"
    history = directory / "history"
    if directory.is_symlink() or history.is_symlink() or not history.is_file() or os.path.lexists(directory / "ready"):
        raise InstallationError("Expected conversation access with task admission closed.")


async def install_financial_state_command(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    """Run a manifest-pinned financial operation without starting a runtime owner."""
    from .deployment_checks import settings as installation_settings
    from .financial_carry import (
        install_financial_state,
        load_manifest,
        target_schemas,
    )
    from .inference_budget import InferenceBudget
    from .postgres import create_engine

    state = read_state(environment)
    if state is None:
        raise InstallationError(INITIALIZATION_SERVICE_FIRST)
    # The carry runs from the persisted installation, not a serving environment:
    # configuration() supplies the recorded keys and refuses a conflicting
    # schema, scope or budget before any mutation. The target schema pair comes
    # from that validated state; the physical database identity is checked on
    # the locked connection before any write.
    with preactivation_provisioning():
        values = configuration(environment, state, role="worker")
        configured = installation_settings(values)
    target = target_schemas(state, values)
    manifest, _digest = load_manifest(args.manifest, args.manifest_sha256, target=target)
    if (manifest.document["source"]["image"] != args.source_image
            or manifest.document["source"]["revision"] != args.source_revision):
        raise InstallationError("The financial manifest source image/revision differs from the command pins.")
    try:
        raw_budget = json.loads(values.get("TASKONAUT_INFERENCE_BUDGET", "null"))
        budget = InferenceBudget.model_validate(raw_budget) if raw_budget is not None else None
    except (ValueError, TypeError):
        raise InstallationError("The inference budget is invalid.") from None
    if budget is None or budget != manifest.grant.budget or budget.digest != manifest.grant.budget_digest:
        raise InstallationError("The recorded inference budget does not equal the protected grant budget.")
    lock_values = {
        "TASKONAUT_DATABASE_URL": configured.database_url,
        "TASKONAUT_NATIVE_DATABASE_SCHEMA": state["native_schema"],
    }
    async with deployment_bootstrap.installation_lock(lock_values):
        engine = create_engine(configured.sqlalchemy_url)
        try:
            if args.command == "repair-financial-recovery-metadata":
                from .financial_carry_repair import repair_financial_recovery_metadata

                return await repair_financial_recovery_metadata(
                    engine, environment, manifest=manifest, target=target,
                    installation_sha256=args.installation_sha256,
                    task_queue=values["TASKONAUT_NATIVE_TASK_QUEUE"],
                    expected_plan_sha256=args.apply_plan_sha256,
                )
            return await install_financial_state(
                engine, environment, manifest=manifest, state_sha256=args.state_sha256, target=target,
            )
        finally:
            await engine.dispose()


def require_financial_state(state: dict) -> tuple[dict | None, dict | None]:
    """The protected grant and its carry receipt exist together or not at all."""
    grant = state.get("operating_inference_grant")
    carry = state.get("financial_carry_receipt")
    if (grant is None) != (carry is None):
        raise InstallationError(
            "The protected operating grant and its financial carry receipt must exist together.",
        )
    return grant, carry


async def recover_maintenance_bootstrap(environment: dict[str, str]) -> dict:
    """Seed the untouched control row on an initialized, still-closed installation."""
    from .postgres import create_engine
    from .product_drain import ProductDrainError, require_untouched_bootstrap
    from .product_schema import PRODUCT_SCHEMA_VERSION, ProductSchemaError, seed_maintenance_bootstrap

    state = read_state(environment)
    if state is None:
        raise InstallationError(INITIALIZATION_SERVICE_FIRST)
    with preactivation_provisioning():
        values = configuration(environment, state, role="worker")
    if values["TASKONAUT_PRODUCT_MODE"] != "existing":
        raise InstallationError("Maintenance bootstrap recovery requires the split installation.")
    if state["phase"] != "initialized" or not state.get("activation_pending"):
        raise InstallationError(
            "Maintenance bootstrap recovery requires the initialized, preactivation installation state."
        )
    if (state.get("upgrade") or state.get("activation_command") or state.get("activation_intent")
            or (state_path(environment).parent / "ingress" / "ready").exists()):
        raise InstallationError(
            "Activation, an upgrade or open ingress already owns this installation; recover it there."
        )
    require_financial_state(state)
    if installed_schema_receipt(state) != PRODUCT_SCHEMA_VERSION:
        raise InstallationError(f"The protected native schema receipt is not {PRODUCT_SCHEMA_VERSION}.")
    recorded = state["revision"]
    if not isinstance(recorded, str) or not re.fullmatch(r"[0-9a-f]{40}", recorded):
        raise InstallationError("The protected installation revision is invalid.")
    async with deployment_bootstrap.installation_lock(values):
        await deployment_bootstrap.verify(values)
        engine = create_engine(values["TASKONAUT_DATABASE_URL"])
        try:
            async def ready(connection) -> None:
                await require_untouched_bootstrap(
                    connection, native_schema=state["native_schema"],
                    task_queue=values["TASKONAUT_NATIVE_TASK_QUEUE"],
                )

            try:
                outcome = await seed_maintenance_bootstrap(engine, schema=state["native_schema"], ready=ready)
            except (ProductSchemaError, ProductDrainError) as error:
                raise InstallationError(str(error)) from None
        finally:
            await engine.dispose()
        if read_state(environment) != state:
            raise InstallationError("The protected installation state changed during the repair.")
        if recorded != values["TASKONAUT_BUILD_SHA"]:
            # Nothing served under the recorded revision, so this verifies the
            # same closed baseline under this image instead of an upgrade edge.
            write_state(environment, {**state, "revision": values["TASKONAUT_BUILD_SHA"]})
    return {
        "maintenance_bootstrap": outcome, "revision": values["TASKONAUT_BUILD_SHA"],
        "previous_revision": recorded, "model_execution": "not_checked",
    }


async def activate(environment: dict[str, str], state: dict, values: dict[str, str]) -> dict:
    require_financial_state(state)
    if state.get("activation_pending"):
        # One-time preactivation gate: the imported rows, receipt and standing
        # projection must match before ingress opens. After activation new
        # budgeted usage is ordinary product data, so this frozen snapshot is
        # never compared again by serving, restart or maintenance. A database
        # receipt left by an interrupted import is refused even when the file
        # has no grant and no configured budget.
        from .financial_carry import target_schemas, verify_activation_carry
        from .inference_budget import InferenceBudget
        from .postgres import create_engine

        target = target_schemas(state, values)
        try:
            raw_budget = json.loads(values.get("TASKONAUT_INFERENCE_BUDGET", "null"))
            budget = InferenceBudget.model_validate(raw_budget) if raw_budget is not None else None
        except (ValueError, TypeError):
            budget = None
        engine = create_engine(values["TASKONAUT_DATABASE_URL"])
        try:
            await verify_activation_carry(engine, state, budget, target)
        finally:
            await engine.dispose()
    await require_default_graph(values)
    if state.get("upgrade"):
        raise InstallationError("Complete the pending maintenance upgrade before opening ingress.")
    ingress(environment, ready=False)
    await health(values)
    status = await control(values, "status")
    if state.get("activation_pending"):
        if "activation_command" not in state:
            if status["generation"] != 0 or status["request_key"] != "bootstrap" or status["state"] != "drained":
                raise InstallationError("Initial activation requires the untouched, drained bootstrap receipt.")
            if any(status["counts"].values()):
                raise InstallationError("Initial activation cannot adopt existing queued or unfinished work.")
            key = state.get("activation_intent") or uuid4().hex
            state.update(activation_intent=key, activation_command=control_intent(values, status, key))
            write_state(environment, state)
        if not confirms(status, state["activation_command"], paused=False) and any(status["counts"].values()):
            raise InstallationError("Initial activation cannot adopt existing queued or unfinished work.")
        status = await reconcile_control(values, "resume", state["activation_command"])
        state["activation_pending"] = False
        write_state(environment, state)
    if status["paused"]:
        raise InstallationError("The installation is in maintenance; inspect and resume that operation explicitly.")
    ingress(environment, ready=True)
    return {"installation": "active", "revision": state["revision"], "model_execution": "not_checked"}


async def require_resumed_checkpoint(values: dict[str, str], pause, status: dict) -> None:
    """Bind the preceding planned pause to the sealed SDK restoration, not just two generation numbers."""
    from sqlalchemy import select

    from .database import Database
    from .maintenance_workspace import RESUME_KIND, MaintenanceWorkspace
    from .models import Event, Turn
    from .product_drain import TERMINAL_TURNS
    from .product_drain_models import ProductDrainReceipt
    from .security import Security
    from .storage import ObjectStore

    settings = deployment_checks.settings(values)
    security = Security(settings.master_key)
    database = Database(settings, security)
    objects = ObjectStore(settings, security)
    try:
        async with database.sessions() as db:
            receipts = (await db.scalars(select(ProductDrainReceipt).where(
                ProductDrainReceipt.generation == pause.generation,
            ).limit(101))).all()
            if not 1 <= len(receipts) <= 100:
                raise InstallationError("The previous pause has no bounded restoration evidence.")
            for row in receipts:
                event = await db.scalar(select(Event).where(
                    Event.identity == f"{RESUME_KIND}:{row.turn_id}:{pause.generation}",
                    Event.kind == RESUME_KIND, Event.turn_id == row.turn_id,
                ))
                turn = await db.get(Turn, row.turn_id)
                if (row.phase != "parked" or row.resumed_generation != status["generation"]
                        or not row.resumed_at or event is None or turn is None or turn.status not in TERMINAL_TURNS
                        or turn.session_id != event.session_id or turn.workflow_id != row.workflow_id):
                    raise InstallationError("The parked execution has not settled on the resumed worker.")
                saved = json.loads(security.unseal(event.content))
                point = MaintenanceWorkspace.model_validate_json(await objects.get(saved["source"]))
                if (saved["generation"] != status["generation"] or saved["intent"] != status["request_fingerprint"]
                        or saved["workflow_run_id"] != row.workflow_run_id or point.phase != "captured"
                        or point.turn_id != row.turn_id or point.session_id != turn.session_id
                        or point.workflow_id != row.workflow_id or point.boundary != row.boundary
                        or point.generation != pause.generation or point.intent_fingerprint != pause.fingerprint):
                    raise InstallationError("The restored checkpoint does not match the recorded drain and resume.")
    finally:
        await database.close()


async def recover_upgrade_drain(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    """Rearm only a resumed, pre-cutover drain. Keep the approved source and target unchanged."""
    from .deployment_guard import pause_pin_from_intent
    from .product_drain import PLANNED_PREFIX, request_fingerprint
    from .product_schema import PRODUCT_SCHEMA_VERSION
    from .runtime_operator import read_runtime_evidence

    source = state_path(environment).absolute()
    state = read_runtime_evidence(source, args.state_sha256)
    upgrade = state.get("upgrade")
    if (state != read_state(environment) or state.get("phase") != "initialized" or state.get("activation_pending")
            or not isinstance(upgrade, dict) or upgrade.get("phase") != "requesting_drain"
            or set(upgrade) - {"serving_owners"} != {"source", "target", "phase", "intent", "drain_command"}
            or state.get("revision") != args.source_revision or upgrade["source"] != args.source_revision
            or upgrade["target"] != args.revision or args.source_revision == args.revision
            or not all(re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (args.revision, args.source_revision))
            or installed_schema_receipt(state) != PRODUCT_SCHEMA_VERSION or not 1 <= args.timeout <= 300):
        raise InstallationError("Recovery requires the exact interrupted source upgrade before cutover.")
    values = configuration(environment, state, role="worker")
    command = upgrade["drain_command"]
    if (values["TASKONAUT_PRODUCT_MODE"] != "existing" or values["TASKONAUT_BUILD_SHA"] != args.controller_revision
            or not isinstance(command, dict)
            or not isinstance(upgrade["intent"], str) or not upgrade["intent"].startswith(PLANNED_PREFIX)
            or command.get("request_key") != upgrade["intent"] or args.resumed_generation < 2):
        raise InstallationError("Only a recorded planned drain can be recovered.")
    pin = pause_pin_from_intent(command, args.resumed_generation - 1, values)
    owners = await health(values, expected_revision=args.source_revision)
    await deployment_bootstrap.verify(values)
    status = await control(values, "status", intent=command)
    worker = command["expected_worker"]
    resume = control_intent(values, status, status["request_key"])
    resume["expected_generation"] = pin.generation
    expected = request_fingerprint(
        paused=False, expected_generation=pin.generation, request_key=resume["request_key"],
        owner_pid=worker["pid"], owner_started=worker["backend_start"],
        source_policy=worker["source_policy"], worker_policy=worker["worker_policy"],
        native_schema=pin.native_schema, task_queue=pin.task_queue,
    )
    if (not confirms(status, resume, paused=False) or status["state"] != "running"
            or resume["expected_worker"] != worker or status["workers"][0]["maintenance_drain"]
            or status["request_fingerprint"] != expected or resume["request_key"] == upgrade["intent"]
            or status["counts"] != {"queued": 0, "parked": 0, "deferred": 0, "unfinished": 0,
                                    "unsafe_turns": 0, "effects": 0, "requests": 0}):
        raise InstallationError("Recovery requires the exact resumed worker with no outstanding work.")
    await require_resumed_checkpoint(values, pin, status)
    if "serving_owners" in upgrade:
        from .deployment_guard import compatible_owners

        if args.controller_revision != args.revision or not isinstance(upgrade["serving_owners"], list):
            raise InstallationError("Use the recorded compatible target for drain recovery.")
        async with compatible_owners(values, owners, worker, expected=upgrade["serving_owners"]):
            require_history_ingress(environment)
    directory = source.parent / "ingress"
    if (await control(values, "status", intent=command) != status
            or not directory.is_dir() or directory.is_symlink() or os.path.lexists(directory / "ready")
            or read_runtime_evidence(source, args.state_sha256) != state or read_state(environment) != state):
        raise InstallationError("The installation or maintenance receipt changed before recovery.")
    intent = PLANNED_PREFIX + uuid4().hex
    upgrade.update(
        previous_drain={"command": command, "resume": resume, "state_sha256": args.state_sha256},
        intent=intent, drain_command=control_intent(values, status, intent),
    )
    write_state(environment, state)
    return await drain_upgrade(environment, state, values, args.timeout)


async def wait_for_idle_source(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    """Observe the source without taking the installation lock or closing admission."""
    state = read_state(environment)
    if (not args.keep_api or not args.source_revision or not state or state.get("upgrade") is not None
            or state["phase"] != "initialized" or state["revision"] != args.source_revision
            or args.revision == args.source_revision or not 1 <= args.wait_idle <= 3600):
        raise InstallationError("Idle wait requires a fresh compatible upgrade and 1-3600 seconds.")
    values = configuration(environment, state, role="worker")
    if values["TASKONAUT_BUILD_SHA"] != args.revision:
        raise InstallationError("Idle wait requires the selected target image.")
    initial = None
    try:
        async with asyncio.timeout(args.wait_idle):
            while True:
                status = await control(values, "status")
                if (status["paused"] or status["state"] != "running" or len(status["workers"]) != 1
                        or read_state(environment) != state or (initial is not None and (
                            status["generation"] != initial["generation"] or status["workers"] != initial["workers"]
                        ))):
                    raise InstallationError("Source changed while waiting for idle.")
                if not any(status["counts"].values()):
                    return status
                if initial is None:
                    initial = status
                await asyncio.sleep(5)
    except TimeoutError:
        raise InstallationError("Idle wait timed out before requesting a pause.") from None


async def begin_upgrade(args: argparse.Namespace, environment: dict[str, str], state: dict, values: dict[str, str]) -> dict:
    from .deployment_guard import compatible_owners
    from .product_drain import PLANNED_PREFIX
    from .product_schema import PRODUCT_SCHEMA_VERSION

    if not re.fullmatch(r"[0-9a-f]{40}", args.revision) or args.revision == state["revision"]:
        raise InstallationError("Select a different release image with its full embedded revision.")
    upgrade = state.get("upgrade")
    build = values["TASKONAUT_BUILD_SHA"]
    source = args.source_revision
    keep_api = getattr(args, "keep_api", False)
    if upgrade is not None and (not isinstance(upgrade, dict) or keep_api != ("serving_owners" in upgrade)):
        raise InstallationError("The recorded upgrade uses a different admission mode.")
    if keep_api and (
        source is None or state.get("activation_pending") is not False
        or "WORKSPACE_PASSWORD" in state.get("secrets", {})
        or state.get("schemas", {}).get("product", {}).get("status") != "ready"
    ):
        raise InstallationError("Keeping the API requires a pinned, active split installation without migration.")
    if source is not None and (
        not re.fullmatch(r"[0-9a-f]{40}", source) or build != args.revision
        or values["TASKONAUT_PRODUCT_MODE"] != "existing" or state.get("activation_pending")
        or installed_schema_receipt(state) != PRODUCT_SCHEMA_VERSION
    ):
        raise InstallationError("Target-image drain requires the exact target and an active matching schema.")
    if state["revision"] != (source or build) or (
        upgrade is None and state["phase"] != "initialized"
    ) or (
        upgrade is not None and (
            state["phase"] not in {"initialized", "upgrading"} or upgrade["source"] != state["revision"]
            or upgrade["target"] != args.revision or upgrade["phase"] not in {"requesting_drain", "drained"}
        )
    ):
        raise InstallationError("The source installation is not a settled baseline.")
    owners = await health(values, expected_revision=state["revision"])
    if source is not None:
        await deployment_bootstrap.verify(values)
    if keep_api and upgrade is None:
        await deployment_checks.check(values)
        await require_default_graph(values)
    status = await control(values, "status")
    observed = getattr(args, "idle_observation", None)
    if observed is not None and (status != observed or upgrade is not None):
        raise InstallationError("Source changed after the idle observation.")
    if upgrade is None:
        if status["paused"]:
            raise InstallationError("Finish the existing maintenance operation before starting an upgrade.")
        intent = PLANNED_PREFIX + uuid4().hex
        upgrade = {
            "source": state["revision"], "target": args.revision, "intent": intent, "phase": "requesting_drain",
            "drain_command": control_intent(values, status, intent),
        }
        if source is not None:
            # Validate the installed worker contract before closing ingress.
            current = await control(values, "status", intent=upgrade["drain_command"])
            if (current["paused"] or current["generation"] != status["generation"]
                    or (keep_api and any(current["counts"].values()))
                    or current["workers"] != status["workers"] or read_state(environment) != state):
                raise InstallationError("The installed source changed during drain preflight.")
    if keep_api:
        initial = "serving_owners" not in upgrade
        if not initial and not isinstance(upgrade["serving_owners"], list):
            raise InstallationError("The initial serving owner receipt is invalid.")
        async with compatible_owners(
            values, owners, upgrade["drain_command"]["expected_worker"], expected=upgrade.get("serving_owners"),
        ) as confirm:
            directory = state_path(environment).parent / "ingress"
            command = upgrade["drain_command"]
            if read_state(environment) != state or upgrade["intent"] != command["request_key"]:
                raise InstallationError("The recorded compatible upgrade changed.")
            if initial or os.path.lexists(directory / "ready"):
                if (directory.is_symlink() or (directory / "ready").is_symlink()
                        or not (directory / "ready").is_file() or (initial and os.path.lexists(directory / "history"))
                        or status["paused"] or status["generation"] != command["expected_generation"]
                        or any(status["counts"].values())):
                    raise InstallationError("Keep the API open and wait for an idle, active source installation.")
            else:
                require_history_ingress(environment)
            upgrade["serving_owners"] = await confirm()
    if state.get("upgrade") is None:
        state["upgrade"] = upgrade
        write_state(environment, state)
    return await drain_upgrade(environment, state, values, args.timeout)


async def drain_upgrade(environment: dict[str, str], state: dict, values: dict[str, str], timeout: int) -> dict:
    from .product_drain import PLANNED_PREFIX

    upgrade = state["upgrade"]
    if "drain_command" not in upgrade:
        raise InstallationError("The earlier upgrade lacks its exact drain command; inspect its native receipt before recovery.")
    if not upgrade["drain_command"].get("request_key", "").startswith(PLANNED_PREFIX):
        raise InstallationError("The earlier upgrade uses a parking drain; inspect and recover it explicitly.")
    ingress(environment, ready=False, history="serving_owners" in upgrade)
    await reconcile_control(values, "request", upgrade["drain_command"])
    async with asyncio.timeout(timeout):
        while True:
            status = await control(values, "status")
            if not confirms(status, upgrade["drain_command"], paused=True):
                raise InstallationError("The drain generation changed while waiting; inspect the recorded operation.")
            if status["state"] == "drained":
                break
            await asyncio.sleep(2)
    state["phase"] = "upgrading"
    upgrade.update(phase="drained", generation=status["generation"])
    write_state(environment, state)
    return {"upgrade": "drained", "source": state["revision"], "target": upgrade["target"]}


def installed_schema_receipt(state: dict) -> str | None:
    if "schemas" not in state:
        return None  # Historical installations use the locked native receipt inventory.
    try:
        version = state["schemas"]["native"]["app_schema"]
        if not isinstance(version, str) or not version:
            raise ValueError
        return version
    except (KeyError, TypeError, ValueError):
        raise InstallationError("The protected native schema receipt is invalid.") from None


def resuming_mcp_upgrade(state: dict) -> bool:
    from .product_schema import MCP_UPGRADE_SOURCE, PRODUCT_SCHEMA_VERSION

    upgrade = state.get("upgrade")
    return (
        state["phase"] == "upgrading" and isinstance(upgrade, dict)
        and upgrade.get("phase") == "migrating" and upgrade.get("native_target") == PRODUCT_SCHEMA_VERSION
        and installed_schema_receipt(state) == MCP_UPGRADE_SOURCE
    )


async def upgrade_mcp_storage(environment: dict, state: dict, values: dict, *, resuming: bool) -> None:
    from .postgres import create_engine
    from .product_schema import MCP_UPGRADE_SOURCE, PRODUCT_SCHEMA_VERSION, upgrade_mcp_schema

    if installed_schema_receipt(state) != MCP_UPGRADE_SOURCE:
        raise InstallationError("The protected installation does not identify the native upgrade source.")

    def record_intent() -> None:
        state["phase"] = "upgrading"
        state["upgrade"].update(phase="migrating", native_target=PRODUCT_SCHEMA_VERSION)
        write_state(environment, state)

    engine = create_engine(deployment_checks.settings(values).sqlalchemy_url)
    try:
        await upgrade_mcp_schema(
            engine, schema=values["TASKONAUT_NATIVE_DATABASE_SCHEMA"],
            source_schema=values["TASKONAUT_DATABASE_SCHEMA"] if values["TASKONAUT_PRODUCT_MODE"] == "existing" else None,
            resuming=resuming, record_intent=record_intent,
        )
    finally:
        await engine.dispose()


async def seed_upgrade_local_administrator(
    environment: dict[str, str], state: dict, values: dict[str, str],
) -> None:
    """Provision the first named local administrator for a drained split upgrade."""
    from app.database import identifier
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from .postgres import create_engine
    from .product_auth import seed_local_admin
    from .product_config import load_product_config

    config = load_product_config(values)
    assert config is not None and config.product_schema and config.native_schema
    settings = deployment_checks.settings(values)
    engine = create_engine(
        settings.sqlalchemy_url,
        connect_args={"server_settings": {"search_path": f'"{config.native_schema}",pg_catalog'}},
    )
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as db:
            await deployment_bootstrap.transfer_external_grants(
                db, config.legacy_settings(), {
                    "WORKSPACE_PASSWORD": state["secrets"]["WORKSPACE_PASSWORD"],
                    "WORKSPACE_MEMBER_PASSWORD": environment.get("WORKSPACE_MEMBER_PASSWORD", ""),
                },
            )
            product_schema = identifier(config.product_schema)
            policy = await db.scalar(text(
                f"SELECT login_policy FROM {product_schema}.authentication_policy WHERE id=1"
            ))
            if policy not in {"local", "both", "sso"}:
                raise InstallationError("The current authentication policy is unavailable.")
            if policy == "sso":
                return
            has_local = await db.scalar(text(
                f"SELECT 1 FROM {product_schema}.users WHERE kind='local' LIMIT 1"
            ))
            if has_local:
                return
            login = environment.get("TASKONAUT_ADMIN_LOGIN", "") or values.get("TASKONAUT_ADMIN_LOGIN", "")
            password = environment.get("TASKONAUT_ADMIN_PASSWORD", "") or values.get("TASKONAUT_ADMIN_PASSWORD", "")
            if not valid_initial_administrator(login, password):
                raise InstallationError(
                    "Provide TASKONAUT_ADMIN_LOGIN and a password of 16–4096 characters "
                    "for the first local administrator."
                )
            try:
                await seed_local_admin(db, config.product_schema, login, password)
            except ValueError as error:
                raise InstallationError(str(error)) from None
    finally:
        await engine.dispose()


async def apply_upgrade(
    environment: dict[str, str], state: dict, values: dict[str, str], *, verify_only: bool = False,
) -> dict:
    """Prepare the drained upgrade, or only verify an already matching target."""
    from .deployment_guard import compatible_owners, recorded_upgrade_pause, split_guard
    from .product_schema import MCP_UPGRADE_SOURCE, PRODUCT_SCHEMA_VERSION

    installed = installed_schema_receipt(state)
    transition = installed == MCP_UPGRADE_SOURCE
    resuming = resuming_mcp_upgrade(state)
    legacy_password = "WORKSPACE_PASSWORD" in state.get("secrets", {})
    if legacy_password and verify_only:
        raise InstallationError(
            "--verify-only cannot migrate the legacy shared-password state; "
            "run apply-upgrade without --verify-only."
        )
    if transition and verify_only:
        raise InstallationError("--verify-only cannot upgrade the native schema.")
    pin = recorded_upgrade_pause(state, values, resuming=resuming)
    upgrade = state["upgrade"]
    keep_api = "serving_owners" in upgrade
    owners = None
    if keep_api:
        from .product_drain import PLANNED_PREFIX

        intent = upgrade["drain_command"]
        if (not verify_only or installed != PRODUCT_SCHEMA_VERSION or resuming
                or state.get("activation_pending") is not False
                or not isinstance(upgrade["serving_owners"], list)
                or not intent["request_key"].startswith(PLANNED_PREFIX)
                or upgrade.get("intent") != intent["request_key"]):
            raise InstallationError("A live API requires the recorded compatible verify-only upgrade.")
        require_history_ingress(environment)
        owners = await health(values, expected_revision=upgrade["source"])
        guard = compatible_owners(
            values, owners, intent["expected_worker"], expected=upgrade["serving_owners"], pin=pin,
        )
    else:
        ingress(environment, ready=False)
        guard = split_guard(values, pin.generation, pin.fingerprint, inspect_installed=not transition,
                            expected_version=installed)
    # During the transition the old receipt and structure are checked in
    # the DDL transaction, still inside the owner lock and pinned pause.
    async with deployment_bootstrap.installation_lock(values), guard as confirm:
        if await asyncio.to_thread(deployment_bootstrap.source_upgrade_state, values) != "current":
            raise InstallationError("The source schema is not current; --verify-only and upgrade require it.")
        schemas = state.get("schemas")
        if (not isinstance(schemas, dict) or not isinstance(schemas.get("product"), dict)
                or schemas["product"].get("status") != "ready"):
            raise InstallationError("The protected product schema receipt is missing or invalid.")
        if transition:
            if read_state(environment) != state:
                raise InstallationError(INSTALLATION_STATE_CHANGED)
            await upgrade_mcp_storage(environment, state, values, resuming=resuming)
        if values.get("TASKONAUT_PRODUCT_MODE") == "existing" and legacy_password:
            await seed_upgrade_local_administrator(environment, state, values)
        native = await deployment_bootstrap.verify(values, upgrade_harness=not verify_only)
        native["app_schema"] = PRODUCT_SCHEMA_VERSION
        prepared = {**state, "phase": "initialized", "revision": values["TASKONAUT_BUILD_SHA"],
                    "schemas": {**schemas, "native": native}, "upgrade": {**upgrade, "phase": "awaiting_resume"}}
        await catalog_provisioning.materialize(
            prepared, deployment_checks.settings(values), revision=values["TASKONAUT_BUILD_SHA"],
        )
        if keep_api:
            if not callable(confirm) or await health(values, expected_revision=upgrade["source"]) != owners:
                raise InstallationError("The source changed while preparing the compatible upgrade.")
            await confirm()
            require_history_ingress(environment)
            if read_state(environment) != state:
                raise InstallationError(INSTALLATION_STATE_CHANGED)
        write_state(environment, prepared)
        state.update(prepared)
    return {"upgrade": "prepared", "revision": state["revision"], "execution": "paused"}


def finish_upgrade(environment: dict[str, str], state: dict) -> None:
    state["last_upgrade"] = state.pop("upgrade")
    state["last_upgrade"]["phase"] = "completed"
    write_state(environment, state)


async def standalone_unsettled(values: dict[str, str]) -> dict[str, int]:
    from sqlalchemy import func, select

    from .database import Database
    from .models import Turn
    from .product_drain import TERMINAL_TURNS, ProductDrainService
    from .security import Security

    configured = deployment_checks.settings(values)
    database = Database(configured, Security(configured.master_key))
    try:
        async with database.sessions.begin() as session:
            turns = await session.scalar(select(func.count()).select_from(Turn).where(
                Turn.status.not_in(TERMINAL_TURNS),
            ))
            effects, requests = await ProductDrainService._unsettled(session)
            return {"turns": turns or 0, "effects": effects, "requests": requests}
    finally:
        await database.close()


async def standalone_upgrade(
    args: argparse.Namespace, environment: dict[str, str], state: dict, values: dict[str, str],
) -> dict:
    from .product_schema import MCP_UPGRADE_SOURCE, PRODUCT_SCHEMA_VERSION

    resuming = resuming_mcp_upgrade(state)
    installed = installed_schema_receipt(state)
    if (
        values["TASKONAUT_PRODUCT_MODE"] != "standalone" or state["revision"] != args.source_revision
        or installed not in {MCP_UPGRADE_SOURCE, PRODUCT_SCHEMA_VERSION}
        or (not resuming and (state["phase"] != "initialized" or state.get("upgrade")))
        or (resuming and (state["upgrade"].get("source") != args.source_revision
                          or state["upgrade"].get("target") != values["TASKONAUT_BUILD_SHA"]))
        or state["revision"] == values["TASKONAUT_BUILD_SHA"] or state.get("standalone_lock_protocol") != 1
    ):
        raise InstallationError("Standalone upgrades require the original stopped installation and a new image revision.")
    with standalone_lock(environment):
        async with deployment_bootstrap.installation_lock(values):
            if read_state(environment) != state:
                raise InstallationError(INSTALLATION_STATE_CHANGED)
            counts = await standalone_unsettled(values)
            if any(counts.values()):
                raise InstallationError(
                    "Unfinished standalone work remains. Restart the old image and finish or reconcile it before upgrading."
                )
            await catalog_provisioning.materialize(
                state, deployment_checks.settings(values), revision=values["TASKONAUT_BUILD_SHA"],
            )
            if not resuming:
                state["upgrade"] = {"source": state["revision"], "target": values["TASKONAUT_BUILD_SHA"]}
            if installed == MCP_UPGRADE_SOURCE:
                await upgrade_mcp_storage(environment, state, values, resuming=resuming)
            native = await deployment_bootstrap.verify(values, upgrade_harness=True)
            native["app_schema"] = PRODUCT_SCHEMA_VERSION
            state["schemas"]["native"] = native
            state.update(phase="initialized", revision=values["TASKONAUT_BUILD_SHA"])
            finish_upgrade(environment, state)
    return {"upgrade": "prepared", "revision": state["revision"]}


def validate_configuration(environment: dict[str, str]) -> dict:
    state = read_state(environment)
    values = configuration(environment, state)
    if state is not None:
        if state["phase"] != "initialized" or state.get("upgrade"):
            raise InstallationError("An installation or maintenance operation is pending; inspect it before startup.")
        if state["revision"] != values["TASKONAUT_BUILD_SHA"]:
            raise InstallationError("The image revision changed; use the maintenance upgrade procedure.")
    else:
        values = configuration(environment, new_state(environment, values))
    deployment_checks.validate(values)
    return {"configuration": "valid", "service_connections": "not_checked"}


async def approve_operating_grant(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    if not 1 <= args.timeout <= 300:
        raise InstallationError("Operating grant approval timeout must be between 1 and 300 seconds.")
    try:
        async with asyncio.timeout(args.timeout):
            return await _approve_operating_grant(args, environment)
    except TimeoutError:
        raise InstallationError("Operating grant approval timed out; inspect protected state before retrying.") from None


async def replace_upgrade_target(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    """Replace only a stopped, drained upgrade target with an independently accepted image."""
    from .deployment_guard import recorded_upgrade_pause, split_guard
    from .runtime_operator import read_runtime_evidence

    if (not 1 <= args.timeout <= 300 or not re.fullmatch(r"[0-9a-f]{40}", args.expected_old_target)
            or not re.fullmatch(r"[0-9a-f]{40}", args.new_target)
            or not re.fullmatch(r"[!-~]{1,500}", args.acceptance_reference)):
        raise InstallationError("The upgrade replacement identity or timeout is invalid.")
    try:
        async with asyncio.timeout(args.timeout):
            state_file = state_path(environment).absolute()
            source = read_runtime_evidence(state_file, args.state_sha256)
            state = read_state(environment)
            if state is None or state != source:
                raise InstallationError("The protected source state changed.")
            upgrade = state.get("upgrade")
            if (state.get("phase") != "upgrading" or not isinstance(upgrade, dict)
                    or upgrade.get("phase") != "drained" or upgrade.get("target") != args.expected_old_target
                    or upgrade.get("source") != state.get("revision")
                    or not isinstance(state.get("revision"), str)
                    or not re.fullmatch(r"[0-9a-f]{40}", state["revision"])
                    or len({state["revision"], args.expected_old_target, args.new_target}) != 3):
                raise InstallationError("Replacement requires the exact stopped and drained source upgrade.")
            history = upgrade.get("target_replacements", [])
            if (not isinstance(history, list) or len(history) >= 100 or any(
                not isinstance(entry, dict)
                or set(entry) != {"previous_target", "new_target", "predecessor_state_sha256", "acceptance_reference"}
                or not all(isinstance(entry.get(name), str) and re.fullmatch(pattern, entry[name]) for name, pattern in (
                    ("previous_target", r"[0-9a-f]{40}"), ("new_target", r"[0-9a-f]{40}"),
                    ("predecessor_state_sha256", r"[0-9a-f]{64}"), ("acceptance_reference", r"[!-~]{1,500}")))
                for entry in history
            ) or any(left["new_target"] != right["previous_target"] for left, right in pairwise(history))
                    or history and history[-1]["new_target"] != args.expected_old_target):
                raise InstallationError("The existing target-replacement receipt is invalid.")
            values = configuration(environment, state, role="worker")
            if values["TASKONAUT_BUILD_SHA"] != args.new_target:
                raise InstallationError("The replacement target does not match this image.")
            pin = recorded_upgrade_pause(state, {**values, "TASKONAUT_BUILD_SHA": args.expected_old_target})
            candidate = copy.deepcopy(state)
            candidate["upgrade"]["target"] = args.new_target
            candidate["upgrade"]["target_replacements"] = [*history, {
                "previous_target": args.expected_old_target, "new_target": args.new_target,
                "predecessor_state_sha256": args.state_sha256, "acceptance_reference": args.acceptance_reference,
            }]
            async with (deployment_bootstrap.installation_lock(values),
                        split_guard(values, pin.generation, pin.fingerprint, inspect_installed=True,
                                     expected_version=installed_schema_receipt(state))):
                if read_state(environment) != source or read_runtime_evidence(state_file, args.state_sha256) != source:
                    raise InstallationError("The protected source state changed.")
                write_state(environment, candidate)
            return {"upgrade": "target_replaced", "source": state["revision"],
                    "previous_target": args.expected_old_target, "target": args.new_target,
                    "execution": "paused"}
    except TimeoutError:
        raise InstallationError("Upgrade target replacement timed out; inspect protected state before retrying.") from None


async def _approve_operating_grant(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    """Install one grant only while the recorded upgrade remains stopped and drained."""
    from .deployment_guard import recorded_upgrade_pause, split_guard
    from .inference_budget import InferenceBudget, OperatingInferenceGrant
    from .runtime_operator import read_runtime_evidence

    manifest = read_runtime_evidence(args.manifest, args.manifest_sha256)
    predecessor = read_runtime_evidence(args.predecessor_configuration, args.predecessor_sha256)
    state_file = state_path(environment).absolute()
    state = read_state(environment)
    if state is None:
        raise InstallationError("The protected source state changed.")
    try:
        grant = OperatingInferenceGrant.model_validate(manifest)
        source_budget = InferenceBudget.model_validate_json(predecessor["TASKONAUT_INFERENCE_BUDGET"])
        if source_budget.digest != grant.predecessor_digest:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise InstallationError("The grant or predecessor policy evidence is invalid.") from None
    existing = state.get("operating_inference_grant")
    serialized = grant.model_dump(mode="json")
    if existing is not None and existing != serialized:
        raise InstallationError("An operating grant already exists and cannot be replaced.")
    if (grant.predecessor_configuration_sha256 != args.predecessor_sha256
            or grant.source_state_sha256 != args.state_sha256):
        raise InstallationError("The grant does not match the protected predecessor and source pins.")
    if existing is not None:
        configuration(environment, state, role="worker")
        if (read_state(environment) != state
                or read_runtime_evidence(args.manifest, args.manifest_sha256) != manifest
                or read_runtime_evidence(args.predecessor_configuration, args.predecessor_sha256) != predecessor):
            raise InstallationError("The protected approval inputs changed.")
        return {"operating_grant": "already_approved", "grant_id": grant.grant_id,
                "budget_digest": grant.budget_digest, "model_execution": "not_requested"}
    source_state = read_runtime_evidence(state_file, args.state_sha256)
    if source_state != state:
        raise InstallationError("The protected source state changed.")
    upgrade = state.get("upgrade")
    if (not isinstance(upgrade, dict)
            or grant.source_revision != state.get("revision")
            or grant.target_revision != upgrade.get("target")):
        raise InstallationError("The grant does not match the protected predecessor and upgrade.")
    candidate = {**state, "operating_inference_grant": serialized}
    values = configuration(environment, candidate, role="worker")
    # The source configuration is separately hash-pinned. Its revision is
    # checked by the recorded upgrade, not against the new image's build file.
    source_environment = {**predecessor, "TASKONAUT_BUILD_SHA": values["TASKONAUT_BUILD_SHA"]}
    configuration(source_environment, {key: value for key, value in state.items() if key != "operating_inference_grant"})
    pin = recorded_upgrade_pause(state, values)
    from .settings import _operating_candidate

    with _operating_candidate.set(candidate):
        deployment_checks.validate(values)
    async with (
        deployment_bootstrap.installation_lock(values),
        split_guard(values, pin.generation, pin.fingerprint, inspect_installed=True,
                     expected_version=installed_schema_receipt(state)),
    ):
        if (read_state(environment) != source_state
                or read_runtime_evidence(state_file, args.state_sha256) != source_state
                or read_runtime_evidence(args.manifest, args.manifest_sha256) != manifest
                or read_runtime_evidence(args.predecessor_configuration, args.predecessor_sha256) != predecessor):
            raise InstallationError("The protected approval inputs changed.")
        if existing is None:
            write_state(environment, candidate)
    return {"operating_grant": "approved", "grant_id": grant.grant_id,
            "budget_digest": grant.budget_digest, "model_execution": "not_requested"}


async def amend_operating_grant(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    if not 1 <= args.timeout <= 300:
        raise InstallationError("Operating grant amendment timeout must be between 1 and 300 seconds.")
    try:
        async with asyncio.timeout(args.timeout):
            return await _amend_operating_grant(args, environment)
    except TimeoutError:
        raise InstallationError("Operating grant amendment timed out; inspect protected state before retrying.") from None


async def _amend_operating_grant(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    """Append one tighter, addition-only amendment to the active operating grant."""
    from .deployment_guard import recorded_upgrade_pause, split_guard
    from .inference_budget import (
        InferenceBudget,
        OperatingInferenceGrant,
        grant_history_entry,
        read_grant_history,
        validate_grant_chain,
    )
    from .runtime_operator import read_runtime_evidence

    manifest = read_runtime_evidence(args.manifest, args.manifest_sha256)
    predecessor = read_runtime_evidence(args.predecessor_configuration, args.predecessor_sha256)
    state_file = state_path(environment).absolute()
    state = read_state(environment)
    if state is None:
        raise InstallationError("The protected source state changed.")
    if state.get("operating_inference_grant") is None:
        raise InstallationError("No operating grant exists to amend; use approve-operating-grant.")
    try:
        grant = OperatingInferenceGrant.model_validate(manifest)
        current = OperatingInferenceGrant.model_validate(state["operating_inference_grant"])
        history = read_grant_history(state.get("operating_inference_grant_history"))
        source_budget = InferenceBudget.model_validate_json(predecessor["TASKONAUT_INFERENCE_BUDGET"])
        validate_grant_chain([*history, current])
    except (ValueError, KeyError, TypeError):
        raise InstallationError("The amended grant or predecessor policy evidence is invalid.") from None
    if source_budget != grant.predecessor_budget or source_budget.digest != grant.predecessor_digest:
        raise InstallationError("The predecessor configuration does not match the amended grant evidence.")
    amended = current.model_dump(mode="json") != grant.model_dump(mode="json")
    if amended:
        try:
            validate_grant_chain([*history, current, grant])
        except ValueError:
            raise InstallationError("The amended grant or predecessor policy evidence is invalid.") from None
    if (grant.predecessor_configuration_sha256 != args.predecessor_sha256
            or grant.source_state_sha256 != args.state_sha256):
        raise InstallationError("The amendment does not match the protected predecessor and source pins.")
    upgrade = state.get("upgrade")
    if (not isinstance(upgrade, dict)
            or grant.source_revision != state.get("revision")
            or grant.target_revision != upgrade.get("target")):
        raise InstallationError("The amendment does not match the protected predecessor and upgrade.")
    if not amended:
        configuration(environment, state, role="worker")
        if (read_state(environment) != state
                or read_runtime_evidence(args.manifest, args.manifest_sha256) != manifest
                or read_runtime_evidence(args.predecessor_configuration, args.predecessor_sha256) != predecessor):
            raise InstallationError("The protected amendment inputs changed.")
        return {"operating_grant": "already_amended", "grant_id": grant.grant_id,
                "budget_digest": grant.budget_digest, "model_execution": "not_requested"}
    source_state = read_runtime_evidence(state_file, args.state_sha256)
    if source_state != state:
        raise InstallationError("The protected source state changed.")
    candidate = {
        **state,
        "operating_inference_grant": grant.model_dump(mode="json"),
        "operating_inference_grant_history": [
            *[grant_history_entry(entry) for entry in history],
            grant_history_entry(current),
        ],
    }
    values = configuration(environment, candidate, role="worker")
    source_environment = {**predecessor, "TASKONAUT_BUILD_SHA": values["TASKONAUT_BUILD_SHA"]}
    configuration(source_environment, state)
    pin = recorded_upgrade_pause(state, values)
    from .settings import _operating_candidate

    with _operating_candidate.set(candidate):
        deployment_checks.validate(values)
    async with (
        deployment_bootstrap.installation_lock(values),
        split_guard(values, pin.generation, pin.fingerprint, inspect_installed=True,
                     expected_version=installed_schema_receipt(state)),
    ):
        if (read_state(environment) != state
                or read_runtime_evidence(state_file, args.state_sha256) != state
                or read_runtime_evidence(args.manifest, args.manifest_sha256) != manifest
                or read_runtime_evidence(args.predecessor_configuration, args.predecessor_sha256) != predecessor):
            raise InstallationError("The protected amendment inputs changed.")
        write_state(environment, candidate)
    return {"operating_grant": "amended", "grant_id": grant.grant_id,
            "budget_digest": grant.budget_digest, "model_execution": "not_requested"}


async def ready(environment: dict[str, str], state: dict, values: dict[str, str]) -> dict:
    if (
        state["phase"] != "initialized" or state["revision"] != values["TASKONAUT_BUILD_SHA"]
        or state.get("upgrade") or state.get("activation_pending")
    ):
        raise InstallationError("Startup or maintenance is incomplete; inspect setup and activation.")
    if values["TASKONAUT_PRODUCT_MODE"] == "existing":
        await health(values)
        status = await control(values, "status")
        if status["paused"] or not (state_path(environment).parent / "ingress/ready").is_file():
            raise InstallationError("The installation has not opened ingress; inspect activation or maintenance.")
    else:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get("http://app:8787/health")
            response.raise_for_status()
            body = response.json()
            expected = {"status": "ok", "engine": "pydantic-ai", "durability": "temporal"}
            if not isinstance(body, dict) or any(body.get(key) != value for key, value in expected.items()):
                raise InstallationError("The application did not return its expected health response.")
    return {
        "installation": "serving", "http": "healthy", "revision": state["revision"],
        "url": values["TASKONAUT_PUBLIC_URL"], "model_execution": "not_checked",
    }


async def reset_administrator_password(
    args: argparse.Namespace, environment: dict[str, str], state: dict, values: dict[str, str],
) -> dict:
    """Reset an existing local administrator without changing sign-in policy."""
    from pydantic import SecretStr
    from sqlalchemy import select, text

    from .database import Database
    from .local_account import change_local_account
    from .models import User
    from .product_schema import PRODUCT_SCHEMA_VERSION
    from .security import Security, check_password

    standalone = values["TASKONAUT_PRODUCT_MODE"] == "standalone"
    if (
        state["phase"] != "initialized" or state["revision"] != values["TASKONAUT_BUILD_SHA"]
        or state.get("upgrade") or state.get("activation_pending")
        or standalone and state.get("standalone_lock_protocol") != 1
        or installed_schema_receipt(state) != PRODUCT_SCHEMA_VERSION
    ):
        raise InstallationError(
            "Administrator recovery requires the initialized installation at the current image revision."
        )
    settings = deployment_checks.settings(values)
    database = Database(settings, Security(settings.master_key))
    try:
        with standalone_lock(environment) if standalone else nullcontext():
            password = read_recovery_password(args.password_stdin)
            async with deployment_bootstrap.installation_lock(values), database.sessions.begin() as db:
                await deployment_bootstrap.verify(values)
                if not standalone:
                    from app.database import identifier

                    schema = values["TASKONAUT_DATABASE_SCHEMA"]
                    await db.execute(text(
                        "SELECT pg_advisory_xact_lock(726941, CAST(CAST(:schema AS regnamespace) AS oid)::int)"
                    ), {"schema": schema})
                row = await db.scalar(
                    select(User).where(User.username == args.login).with_for_update()
                )
                if row is None:
                    raise InstallationError(
                        "The configured local administrator does not exist; this command never creates one."
                    )
                if not row.enabled or row.role != "admin":
                    raise InstallationError("The configured local administrator is not an enabled administrator.")
                if not standalone and (
                    not row.id.startswith("local:")
                    or not await db.scalar(text(
                        f"SELECT 1 FROM {identifier(schema)}.users WHERE id=:id AND kind='local' FOR UPDATE"
                    ), {"id": row.id})
                ):
                    raise InstallationError("The configured administrator is not an existing local account.")
                if await asyncio.to_thread(check_password, password, row.password):
                    raise InstallationError("The new administrator password must differ from the current password.")
                await change_local_account(database, db, row, {"password": SecretStr(password)})
                return {"administrator": row.username, "password": "changed", "sessions": "revoked"}
    finally:
        await database.close()


async def verify_refusal_history(runtime, submission_id: str, root_run_id: str, reviewer_run_id: str) -> dict:
    """Bind immutable answer histories for a later owner release. Never dispatch a write to the tracker."""
    from sqlalchemy import select

    from .acceptance_models import AcceptanceDispatch
    from .goal_models import Goal
    from .models import Event, Session, Turn
    from .refusal_history import refusal_proof
    from .saved_answer_history import verified_saved_answer

    if not re.fullmatch(r"[a-f0-9]{64}", submission_id) or root_run_id == reviewer_run_id:
        raise PermissionError("Expected one submission and two distinct workflow runs.")
    database = runtime.database
    service = database.acceptance
    async with database.sessions() as db:
        row, _ = await service.load(db, submission_id)
        dispatch = await db.get(AcceptanceDispatch, submission_id)
        if dispatch is None or dispatch.state != "blocked" or not dispatch.reviewer_turn_id:
            raise PermissionError("The submission has no blocked independent review.")
        root = await db.get(Turn, row.turn_id)
        reviewer = await db.get(Turn, dispatch.reviewer_turn_id)
        if root is None or reviewer is None or root.session_id == reviewer.session_id:
            raise PermissionError("The two independent turns are unavailable.")
        recovery = await db.scalar(select(Event).where(Event.identity == f"plan-resume:{root.id}"))

    client = await runtime.connect()
    root_answer = await verified_saved_answer(client, runtime.security, root, root_run_id, recovery=recovery)
    review_answer = await verified_saved_answer(client, runtime.security, reviewer, reviewer_run_id)
    async with database.sessions.begin() as db:
        session = await db.get(Session, root.session_id, with_for_update=True)
        goal = await db.get(Goal, root.session_id)
        if session is None or session.active_turn is not None or goal is None or goal.source_turn_id != root.id:
            raise PermissionError("The source goal is no longer idle and current.")
        await database.goals.saved_actor(db, goal)
        proof = await refusal_proof(database, db, submission_id, root_answer, review_answer)
        receipt = await service.record(db, submission_id, "refusal_history", "release", proof)
        return {"submission_id": submission_id, "receipt_id": receipt.id, "tracker_operation": "not_requested"}


async def dispatch(args: argparse.Namespace, environment: dict[str, str]) -> dict:
    if args.command == "validate":
        return validate_configuration(environment)
    if args.command == "approve-operating-grant":
        return await approve_operating_grant(args, environment)
    if args.command == "amend-operating-grant":
        return await amend_operating_grant(args, environment)
    if args.command == "replace-upgrade-target":
        return await replace_upgrade_target(args, environment)
    if args.command == "recover-upgrade-drain":
        try:
            async with asyncio.timeout(360):
                return await recover_upgrade_drain(args, environment)
        except InstallationError:
            raise
        except Exception:  # noqa: BLE001 - never include private checkpoint or database contents in CLI output.
            raise InstallationError("Drain recovery failed; inspect the saved intent and native receipt.") from None
    if args.command == "namespace":
        if environment.get("TASKONAUT_TEMPORAL_MODE") != "bundled":
            raise InstallationError("Namespace creation is restricted to the bundled Temporal server.")
        from google.protobuf.duration_pb2 import Duration
        from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest, RegisterNamespaceRequest
        from temporalio.client import Client
        from temporalio.service import RPCError, RPCStatusCode

        with preactivation_provisioning():
            # This pre-step reads only Temporal; the persisted scope wins over
            # the environment and the budget gate stays on the serving path.
            values = configuration(environment, read_state(environment))
        async with asyncio.timeout(60):
            client = await Client.connect(values["TEMPORAL_ADDRESS"], namespace=values["TEMPORAL_NAMESPACE"])
            request = DescribeNamespaceRequest(namespace=values["TEMPORAL_NAMESPACE"])
            try:
                await client.workflow_service.describe_namespace(request)
            except RPCError as error:
                if error.status != RPCStatusCode.NOT_FOUND:
                    raise InstallationError("Cannot verify the bundled Temporal namespace.") from None
                await client.workflow_service.register_namespace(RegisterNamespaceRequest(
                    namespace=values["TEMPORAL_NAMESPACE"],
                    workflow_execution_retention_period=Duration(seconds=7 * 86400),
                ))
                await client.workflow_service.describe_namespace(request)
        return {"temporal_namespace": "ready"}
    if args.command == "initialize":
        return await initialize(environment)
    if args.command in {"install-financial-state", "repair-financial-recovery-metadata"}:
        return await install_financial_state_command(args, environment)
    state = read_state(environment)
    if state is None:
        raise InstallationError(INITIALIZATION_SERVICE_FIRST)
    if args.command == "recover-setup":
        with preactivation_provisioning():
            values = configuration(environment, state, role="worker")
            if state["phase"] not in {"prepared", "failed"} or state["revision"] != values["TASKONAUT_BUILD_SHA"]:
                raise InstallationError("Setup recovery requires the original failed installation and image.")
            validate_initial_administrator(values)
            async with deployment_bootstrap.installation_lock(values):
                await deployment_checks.check(values)
                schemas = await deployment_bootstrap.provision(values, fresh=True, recovery=True)
            state.update(phase="initialized", schemas=schemas)
            write_state(environment, state)
            return {"installation": "initialized", "revision": state["revision"]}
    if args.command == "recover-maintenance-bootstrap":
        return await recover_maintenance_bootstrap(environment)
    values = configuration(environment, state, role="worker")
    if args.command == "reset-administrator-password":
        return await reset_administrator_password(args, environment, state, values)
    if args.command == "ready":
        return await ready(environment, state, values)
    if args.command == "begin-upgrade":
        return await begin_upgrade(args, environment, state, values)
    if args.command == "apply-upgrade":
        return await apply_upgrade(environment, state, values, verify_only=args.verify_only)
    if args.command == "standalone-upgrade":
        return await standalone_upgrade(args, environment, state, values)
    if args.command == "check":
        checks = await deployment_checks.check(values)
        schema = await deployment_bootstrap.verify(values)
        return {"checks": checks, "schemas": schema, "model_execution": "not_checked"}
    if args.command == "activate":
        if state["phase"] != "initialized" or state["revision"] != values["TASKONAUT_BUILD_SHA"]:
            raise InstallationError("Activation requires the initialized image revision.")
        async with deployment_bootstrap.installation_lock(values):
            if read_state(environment) != state:
                raise InstallationError(INSTALLATION_STATE_CHANGED)
            return await activate(environment, state, values)
    if args.command == "status":
        return await control(values, "status")
    if args.command == "install-first-graph":
        from fastapi import HTTPException

        from .agent_graph_installation import GraphInstallation, configure_default_graph
        from .default_workflow import build_default_workflow
        from .product_auth import authenticate_local
        from .product_config import load_product_config
        from .product_drain_models import bootstrap_state
        from .product_schema import PRODUCT_SCHEMA_VERSION
        from .runtime import Runtime

        if (values["TASKONAUT_PRODUCT_MODE"] != "existing" or state["phase"] != "initialized"
                or state["revision"] != values["TASKONAUT_BUILD_SHA"] or not state.get("activation_pending")
                or state.get("upgrade") or state.get("activation_command") or state.get("activation_intent")
                or installed_schema_receipt(state) != PRODUCT_SCHEMA_VERSION
                or (state_path(environment).parent / "ingress" / "ready").exists()):
            raise InstallationError("First graph installation requires the closed, initialized fresh split installation and current revision.")
        if args.password_stdin:
            password = sys.stdin.readline(4098)
            if len(password) > 4096 or not password:
                raise InstallationError("Administrator password input is empty or too long.")
            password = password.removesuffix("\n").removesuffix("\r")
        elif sys.stdin.isatty():
            password = getpass.getpass("Administrator password: ")
        else:
            raise InstallationError("Use --password-stdin for redirected password input.")
        if not password or len(password) > 4096:
            raise InstallationError("Administrator password input is empty or too long.")
        async with deployment_bootstrap.installation_lock(values):
            if read_state(environment) != state:
                raise InstallationError(INSTALLATION_STATE_CHANGED)
            await deployment_bootstrap.verify(values)
            runtime = Runtime(deployment_checks.settings(values), product_config=load_product_config(values))
            try:
                product = runtime.product
                identity = runtime.product_identity
                if product is None or identity is None:
                    raise InstallationError("First graph installation requires the existing product runtime.")
                await provision_runtime_catalog(runtime)
                # The initial graph is published while all serving roles are still stopped.
                await product.start(serving=False)
                principal_id = await authenticate_local(runtime, args.login, password, admin_only=True)
                del password
                principal = await identity.current(principal_id)
                if not principal.enabled or principal.role != "admin":
                    raise PermissionError("An enabled administrator is required.")
                async with runtime.database.sessions.begin() as db:
                    actor = await identity.project_native_user(db, principal)
                    auth_version = actor.auth_version
                bootstrap = bootstrap_state()
                intent = GraphInstallation(
                    operation_id=uuid4().hex, actor_auth_version=auth_version,
                    actor_authority_version=principal.authority_version,
                    generation=bootstrap["generation"], drain_request_key=bootstrap["request_key"],
                    source_policy=bootstrap["source_policy"],
                    expected_default=None, expected_version=0, definition=build_default_workflow(args.model),
                )
                digest = hashlib.sha256(intent.model_dump_json().encode()).hexdigest()
                return await configure_default_graph(runtime, intent, digest, principal.id, first_install=True)
            except (HTTPException, PermissionError, ValueError):
                raise InstallationError("First graph installation refused; check administrator authentication, bootstrap state and model compatibility.") from None
            finally:
                await runtime.close()
    if args.command == "configure-default-graph":
        if values["TASKONAUT_PRODUCT_MODE"] != "existing" or state["phase"] != "initialized":
            raise InstallationError("Graph configuration requires an initialized existing product installation.")
        await deployment_bootstrap.verify(values)
        from fastapi import HTTPException

        from .agent_graph_installation import configure_default_graph, read_graph_installation
        from .product_config import load_product_config
        from .runtime import Runtime
        try:
            intent = read_graph_installation(args.manifest, args.manifest_sha256)
        except ValueError:
            raise InstallationError("Graph manifest identity or validation failed; no configuration was written.") from None
        runtime = Runtime(deployment_checks.settings(values), product_config=load_product_config(values))
        try:
            await provision_runtime_catalog(runtime)
            async with asyncio.timeout(args.timeout):
                return await configure_default_graph(runtime, intent, args.manifest_sha256, args.actor_id)
        except (HTTPException, PermissionError, ValueError):
            raise InstallationError("Graph configuration was refused; inspect the current actor, maintenance fence and operation receipt before retrying.") from None
        finally:
            await runtime.close()
    if args.command in {"capture-workspace-runtime-source", "finalize-workspace-runtime-source", "publish-workspace-runtime-repair"}:
        raise InstallationError("Retained computers are read-only; runtime capture and repair are disabled.")
    if args.command in {"verify-runtime-acceptance", "verify-refusal-history", "inspect-rollout"}:
        if not 1 <= args.timeout <= 60:
            raise InstallationError("Acceptance verification timeout must be between 1 and 60 seconds.")
        from .product_config import load_product_config
        from .runtime import Runtime

        try:
            async with asyncio.timeout(args.timeout), deployment_bootstrap.installation_lock(values):
                state = read_state(environment)
                if state is None:
                    raise InstallationError("Acceptance verification requires an initialized installation.")
                values = configuration(environment, state, role="worker")
                if (values["TASKONAUT_PRODUCT_MODE"] != "existing" or state["phase"] != "initialized"
                        or state["revision"] != values["TASKONAUT_BUILD_SHA"]
                        or state.get("activation_pending") or state.get("upgrade")):
                    raise InstallationError("Acceptance verification requires the active initialized image without a pending upgrade.")
                await deployment_bootstrap.verify(values)
                runtime = Runtime(deployment_checks.settings(values), product_config=load_product_config(values))
                try:
                    if args.command == "inspect-rollout":
                        from .deployment_rollout import RolloutImageMismatch, RolloutTarget, inspect_rollout
                        from .runtime_operator import read_runtime_evidence

                        target = RolloutTarget.model_validate(read_runtime_evidence(args.target, args.target_sha256))
                        if runtime.product is None:
                            raise InstallationError("Rollout inspection requires the existing product resources.")
                        await runtime.product.start(serving=False)
                        try:
                            return await inspect_rollout(runtime.database.acceptance, target)
                        except RolloutImageMismatch:
                            raise InstallationError("Rollout image does not match the producer image.") from None
                    if args.command == "verify-refusal-history":
                        return await verify_refusal_history(
                            runtime, args.submission_id, args.root_run_id, args.reviewer_run_id,
                        )
                    return await runtime.database.acceptance.verify_runtime_operator(
                        args.operator_evidence, args.evidence_sha256,
                    )
                finally:
                    await runtime.close()
        except TimeoutError:
            raise InstallationError("Acceptance verification timed out.") from None
        except InstallationError:
            raise
        except Exception:  # noqa: BLE001 - operator ingress must not print evidence or database details.
            raise InstallationError("Acceptance verification failed; inspect the installation and receipt.") from None
    if args.command == "reconcile-inference-failure":
        # This command verifies existing schemas, but starts no runtime owner,
        # model client, Temporal poller, migration, drain or activation.
        if values["TASKONAUT_PRODUCT_MODE"] != "existing" or state["phase"] != "initialized":
            raise InstallationError("Inference reconciliation requires the existing product installation.")
        await deployment_bootstrap.verify(values)
        from .product_config import load_product_config
        from .product_inference_recovery import ProductInferenceRecovery, read_failure_evidence
        from .runtime import Runtime
        runtime = Runtime(deployment_checks.settings(values), product_config=load_product_config(values))
        try:
            if runtime.product_inference is None:
                raise InstallationError("Inference reconciliation requires the existing product installation.")
            evidence = read_failure_evidence(args.gateway_evidence, args.evidence_sha256)
            reconciled = await ProductInferenceRecovery(runtime.product_inference).reconcile_failed_response(
                args.request_id, evidence, args.evidence_sha256,
            )
            return {"request_id": args.request_id, "failure_reconciled": reconciled,
                    "model_execution": "not_requested"}
        finally:
            await runtime.close()
    if args.command == "pause":
        if state.get("upgrade"):
            raise InstallationError("An upgrade already owns the maintenance pause.")
        ingress(environment, ready=False)
        await control(values, "request")
        async with asyncio.timeout(args.timeout):
            while True:
                status = await control(values, "status")
                if status["state"] == "drained":
                    return status
                await asyncio.sleep(2)
    if args.command in {"resume", "finalize-upgrade-paused"}:
        if state["phase"] != "initialized" or state["revision"] != values["TASKONAUT_BUILD_SHA"]:
            raise InstallationError("Resume requires the prepared image revision.")
        upgrade = state.get("upgrade")
        generation = getattr(args, "upgrade_generation", None)
        if generation is not None and (not upgrade or generation != upgrade.get("generation")):
            raise InstallationError("The requested upgrade generation is not pending.")
        keep_api = isinstance(upgrade, dict) and "serving_owners" in upgrade
        finalize = args.command == "finalize-upgrade-paused"
        if keep_api:
            if not finalize and (generation is None or not upgrade or upgrade.get("phase") != "resuming"):
                raise InstallationError("Finalize the compatible release and supply its exact upgrade generation.")
            require_history_ingress(environment)
        else:
            ingress(environment, ready=False)
        await require_default_graph(values)
        owners = await health(values)
        if finalize or (upgrade and upgrade.get("phase") == "awaiting_resume"):
            from .deployment_guard import pause_pin_from_intent
            from .product_drain import guard_pause
            from .product_drain_cli import DrainCommand

            if (not upgrade or upgrade.get("phase") != "awaiting_resume"
                    or upgrade.get("target") != state["revision"]
                    or not isinstance(upgrade.get("source"), str)
                    or not re.fullmatch(r"[0-9a-f]{40}", upgrade["source"])
                    or upgrade["source"] == upgrade["target"] or "drain_command" not in upgrade):
                raise InstallationError("The recorded target upgrade is not ready for paused finalization.")
            intent = DrainCommand.model_validate(upgrade["drain_command"]).model_dump(exclude_none=True)
            if (intent.get("native_schema") != values["TASKONAUT_NATIVE_SCHEMA"]
                    or intent.get("task_queue") != values["TASKONAUT_NATIVE_TASK_QUEUE"]
                    or "expected_worker" not in intent or "expected_generation" not in intent
                    or "request_key" not in intent):
                raise InstallationError("The recorded drain command does not match the installation.")
            status = await control(values, "status")
            if (status["state"] != "drained" or status["generation"] != upgrade["generation"]
                    or not confirms(status, intent, paused=True)):
                raise InstallationError(MAINTENANCE_DRAIN_CHANGED)
            if finalize:
                await deployment_checks.check(values)
                await deployment_bootstrap.verify(values)
            pin = pause_pin_from_intent(intent, upgrade["generation"], values)
            async with guard_pause(values["TASKONAUT_DATABASE_URL"], pin, allow_workers=True) as status:
                if not confirms(status, intent, paused=True) or read_state(environment) != state:
                    raise InstallationError(MAINTENANCE_DRAIN_CHANGED)
                # The live generation and worker must not be reselected by a later resume Job.
                resume = control_intent(values, status, uuid4().hex)
                if keep_api:
                    from .deployment_guard import compatible_owners

                    async with compatible_owners(values, owners, resume["expected_worker"]) as confirm:
                        require_history_ingress(environment)
                        upgrade["target_owners"] = await confirm()
                upgrade.update(phase="resuming", resume_command=resume)
                write_state(environment, state)
            if finalize:
                return {"upgrade": "resuming", "execution": "paused", "generation": status["generation"]}
        if upgrade:
            if (upgrade["phase"] != "resuming" or upgrade.get("target") != state["revision"]
                    or not upgrade.get("drain_command") or not upgrade.get("resume_command")
                    or upgrade["resume_command"].get("expected_generation") != upgrade["generation"]):
                raise InstallationError("Inspect the pending upgrade and exact maintenance generation before resume.")
            if keep_api:
                from .deployment_guard import compatible_owners

                if not isinstance(upgrade.get("target_owners"), list) or read_state(environment) != state:
                    raise InstallationError("The target changed before admission.")
                async with compatible_owners(
                    values, owners, upgrade["resume_command"]["expected_worker"], expected=upgrade["target_owners"],
                ):
                    require_history_ingress(environment)
            status = await reconcile_control(values, "resume", upgrade["resume_command"], drain=upgrade["drain_command"])
        else:
            status = await control(values, "status")
            if status["paused"]:
                status = await control(values, "resume")
        if status["paused"]:
            raise InstallationError("The worker did not confirm resume; ingress remains closed.")
        if upgrade:
            finish_upgrade(environment, state)
        ingress(environment, ready=True)
        return status
    raise InstallationError("Unsupported installation command.")


async def provision_runtime_catalog(runtime) -> None:
    """Bind the gateway catalog for a maintenance check that never starts services."""
    from .gateway_catalog import GatewayCatalogError

    try:
        await runtime.provision_gateway_catalog()
    except GatewayCatalogError as error:
        raise InstallationError(str(error)) from None


async def require_default_graph(values: dict[str, str]) -> None:
    from .product_config import load_product_config
    from .runtime import Runtime

    runtime = Runtime(deployment_checks.settings(values), product_config=load_product_config(values))
    try:
        await provision_runtime_catalog(runtime)
        async with runtime.database.sessions() as db:
            reference = await runtime.database.graphs.selected(db)
            if reference is None:
                raise InstallationError("Explicitly configure a published default graph before reopening admission.")
            publication = await runtime.database.graphs.executable(db, reference)
            from .agent_graph_contracts import AgentGraphDefinition
            from .models import User
            author = await db.get(User, publication.author_id)
            if author is None or not author.enabled or author.role != "admin":
                raise InstallationError("The default graph requires a current enabled administrator's publication.")
            runtime.database.graphs.validate(AgentGraphDefinition.model_validate_json(publication.definition), author)
    finally:
        await runtime.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in (
        "validate", "ready", "check", "activate", "status", "namespace",
        "recover-maintenance-bootstrap", "finalize-upgrade-paused",
    ):
        commands.add_parser(command)
    resume = commands.add_parser("resume")
    resume.add_argument("--upgrade-generation", type=int, help="Require this pending upgrade's drained generation.")
    for command in ("initialize", "recover-setup"):
        setup = commands.add_parser(command)
        setup.add_argument("--admin-password-stdin", action="store_true")
    apply_upgrade_command = commands.add_parser("apply-upgrade")
    apply_upgrade_command.add_argument(
        "--verify-only", action="store_true",
        help="Require the source schemas and native manifest to already match the target; never migrate.",
    )
    apply_upgrade_command.add_argument("--admin-password-stdin", action="store_true")
    upgrade = commands.add_parser("begin-upgrade")
    upgrade.add_argument("--revision", required=True)
    upgrade.add_argument("--source-revision", help="Drain from the exact target image with a pinned running source.")
    upgrade.add_argument("--keep-api", action="store_true",
                         help="Keep conversation reads live for a verified compatible split release.")
    upgrade.add_argument("--timeout", type=int, default=900)
    upgrade.add_argument("--wait-idle", type=int, default=0,
                         help="Wait up to this many seconds for idle before a fresh --keep-api upgrade.")
    recovery = commands.add_parser("recover-upgrade-drain")
    recovery.add_argument("--source-revision", required=True)
    recovery.add_argument("--controller-revision", required=True)
    recovery.add_argument("--revision", required=True)
    recovery.add_argument("--state-sha256", required=True)
    recovery.add_argument("--resumed-generation", required=True, type=int)
    recovery.add_argument("--timeout", type=int, default=120)
    financial = commands.add_parser("install-financial-state")
    for option in ("manifest", "manifest-sha256", "state-sha256", "source-image", "source-revision"):
        financial.add_argument("--" + option, required=True)
    repair_financial = commands.add_parser("repair-financial-recovery-metadata")
    for option in ("manifest", "manifest-sha256", "installation-sha256", "source-image", "source-revision"):
        repair_financial.add_argument("--" + option, required=True)
    repair_financial.add_argument("--apply-plan-sha256")
    reconcile = commands.add_parser("reconcile-inference-failure")
    reconcile.add_argument("--request-id", required=True, type=lambda value: str(UUID(value)))
    reconcile.add_argument("--gateway-evidence", required=True)
    reconcile.add_argument("--evidence-sha256", required=True)
    operator = commands.add_parser("verify-runtime-acceptance")
    operator.add_argument("--operator-evidence", required=True)
    operator.add_argument("--evidence-sha256", required=True)
    operator.add_argument("--timeout", type=int, default=60)
    rollout = commands.add_parser("inspect-rollout")
    rollout.add_argument("--target", required=True)
    rollout.add_argument("--target-sha256", required=True)
    rollout.add_argument("--timeout", type=int, default=60)
    refusal = commands.add_parser("verify-refusal-history")
    refusal.add_argument("--submission-id", required=True)
    for role in ("root", "reviewer"):
        refusal.add_argument(f"--{role}-run-id", required=True, type=lambda value: str(UUID(value)))
    refusal.add_argument("--timeout", type=int, default=60)
    grant = commands.add_parser("approve-operating-grant")
    for option in ("manifest", "manifest-sha256", "predecessor-configuration", "predecessor-sha256", "state-sha256"):
        grant.add_argument("--" + option, required=True)
    grant.add_argument("--timeout", type=int, default=60)
    amendment = commands.add_parser("amend-operating-grant")
    for option in ("manifest", "manifest-sha256", "predecessor-configuration", "predecessor-sha256", "state-sha256"):
        amendment.add_argument("--" + option, required=True)
    amendment.add_argument("--timeout", type=int, default=60)
    replacement = commands.add_parser("replace-upgrade-target")
    for option in ("expected-old-target", "new-target", "state-sha256", "acceptance-reference"):
        replacement.add_argument("--" + option, required=True)
    replacement.add_argument("--timeout", type=int, default=60)
    graph = commands.add_parser("configure-default-graph")
    graph.add_argument("--manifest", required=True)
    graph.add_argument("--manifest-sha256", required=True)
    graph.add_argument("--actor-id", required=True)
    graph.add_argument("--timeout", type=int, default=60)
    first_graph = commands.add_parser("install-first-graph")
    first_graph.add_argument("--model", required=True)
    first_graph.add_argument("--login", required=True)
    first_graph.add_argument("--password-stdin", action="store_true")
    for command in ("capture-workspace-runtime-source", "finalize-workspace-runtime-source", "publish-workspace-runtime-repair"):
        repair = commands.add_parser(command)
        repair.add_argument("--manifest", required=True)
        repair.add_argument("--evidence-sha256", required=True)
        repair.add_argument("--timeout", type=int, default=900)
    offline = commands.add_parser("standalone-upgrade")
    offline.add_argument("--source-revision", required=True)
    pause = commands.add_parser("pause")
    pause.add_argument("--timeout", type=int, default=900)
    serve = commands.add_parser("serve")
    serve.add_argument("role", choices=["standalone", "api", "coordinator", "broker", "worker"])
    reset_admin = commands.add_parser("reset-administrator-password")
    reset_admin.add_argument("--login", default="admin")
    reset_admin.add_argument("--password-stdin", action="store_true")
    args = parser.parse_args()
    environment = dict(os.environ)
    try:
        if args.command in {"initialize", "recover-setup", "apply-upgrade"} and args.admin_password_stdin:
            environment["TASKONAUT_ADMIN_PASSWORD"] = read_recovery_password(True)
        if args.command == "serve":
            state = read_state(environment)
            if state is None or state["phase"] != "initialized":
                raise InstallationError("Wait for initialization to complete before starting the application.")
            values = configuration(environment, state, role=args.role)
            if state["revision"] != values["TASKONAUT_BUILD_SHA"]:
                raise InstallationError("Use the initialized image revision or the maintenance upgrade procedure.")
            if (args.role == "standalone") != (values["TASKONAUT_PRODUCT_MODE"] == "standalone"):
                raise InstallationError("The selected role does not match the persisted installation topology.")
            os.environ.update(values)
            for name in ("TASKONAUT_ADMIN_LOGIN", "TASKONAUT_ADMIN_PASSWORD", "WORKSPACE_PASSWORD", "WORKSPACE_MEMBER_PASSWORD"):
                os.environ.pop(name, None)
            from .product_start import main as start
            lock = standalone_lock(environment) if args.role == "standalone" else nullcontext()
            with lock:
                start(["serve", "--host", "0.0.0.0", "--port", "8787"])
            return
        if args.command in {"validate", "ready", "status"}:
            # Atomic state-file replacement gives readers a coherent snapshot.
            # Read-only checks must not wait behind a long-running maintenance command.
            print(json.dumps(asyncio.run(dispatch(args, environment)), sort_keys=True))
            return
        if args.command in {
            "approve-operating-grant", "amend-operating-grant", "replace-upgrade-target", "recover-upgrade-drain",
        }:
            from .deployment_guard import installation_file_lock

            with installation_file_lock(str(state_path(environment).parent.absolute())):
                print(json.dumps(asyncio.run(dispatch(args, environment)), sort_keys=True))
            return
        if args.command == "begin-upgrade" and args.wait_idle:
            args.idle_observation = asyncio.run(wait_for_idle_source(args, environment))
        lock = state_path(environment).parent / ".installation.lock"
        lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock.open("a") as handle:
            os.chmod(lock, 0o600)
            fcntl.flock(handle, fcntl.LOCK_EX)
            print(json.dumps(asyncio.run(dispatch(args, environment)), sort_keys=True))
    except InstallationError as error:
        parser.exit(1, str(error) + "\n")
    except (OSError, ValueError, RuntimeError, httpx.HTTPError, psycopg.Error, asyncpg.PostgresError, SQLAlchemyError, RPCError):
        parser.exit(1, "The installation operation failed. Inspect component health and the persisted state before retrying.\n")


if __name__ == "__main__":
    main()
