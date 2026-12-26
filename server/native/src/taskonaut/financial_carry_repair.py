"""Receipt-bound repair of preactivation recovery-scheduler metadata only."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .deployment_config import InstallationError, read_state
from .financial_carry import (
    RECEIPT,
    REQUEST_COLUMNS,
    REQUESTS,
    USAGE,
    USAGE_COLUMNS,
    Manifest,
    TargetSchemas,
    _db_rows,
    _lock,
    _preflight,
    _qualify,
    _receipt_fields,
    _row_hash,
    _schema,
    _schema_receipt_ready,
    _state_sha256,
    actual_database_identity,
    bind_carried_request_membership,
    compare_reference,
    sha256,
)
from .inference_budget import grant_history_entry
from .product_drain import require_untouched_bootstrap
from .product_drain_models import ProductDrainState
from .product_inference import read_standing_budget

SCHEDULER_FIELDS = frozenset({"recovery_attempts", "next_attempt_at"})


def scheduler_repairs(
    manifest: Manifest, requests: list[list[Any]], usage: list[list[Any]],
) -> list[dict[str, Any]]:
    expected_ledger = {row["id"]: row for row in manifest.requests}
    actual = [dict(zip(REQUEST_COLUMNS, row, strict=True)) for row in requests]
    actual_by_id = {row["id"]: row for row in actual}
    if len(actual) != len(actual_by_id) or set(actual_by_id) != set(expected_ledger):
        raise InstallationError("The protected ledger differs from the financial carry manifest.")
    if _row_hash(USAGE_COLUMNS, usage) != _row_hash(
        USAGE_COLUMNS, [[row[key] for key in USAGE_COLUMNS] for row in manifest.usage],
    ):
        raise InstallationError("The imported usage rows differ from the protected manifest.")
    repairs = []
    for request_id, original in expected_ledger.items():
        row = actual_by_id[request_id]
        changed = {key for key in REQUEST_COLUMNS if row[key] != original[key]}
        if changed - SCHEDULER_FIELDS:
            raise InstallationError("An imported request differs outside recovery-scheduler metadata.")
        if changed:
            if (type(row["recovery_attempts"]) is not int
                    or row["recovery_attempts"] < original["recovery_attempts"]):
                raise InstallationError("An imported recovery attempt counter is inconsistent.")
            repairs.append({"id": request_id, **{key: original[key] for key in SCHEDULER_FIELDS}})
    return sorted(repairs, key=lambda row: row["id"])


def _repair_installation_context(
    environment: Mapping[str, str], manifest: Manifest, target: TargetSchemas, installation_sha256: str,
):
    if (manifest.target.product_schema, manifest.target.native_schema) != (
            target.product_schema, target.native_schema):
        raise InstallationError("The financial manifest target differs from the protected installation target.")
    native_schema = _schema(target.native_schema, "target native schema")
    product_schema = _schema(target.product_schema, "target product schema")
    state = read_state(environment)
    if (not state or not isinstance(state.get("financial_carry_receipt"), dict)
            or _state_sha256(environment) != installation_sha256):
        raise InstallationError("The protected installation state differs from its repair pin.")
    carry = state["financial_carry_receipt"]
    _preflight(state, environment, manifest, carry.get("state_sha256", ""))
    if (state.get("operating_inference_grant") != manifest.grant.model_dump(mode="json")
            or state.get("operating_inference_grant_history") != [grant_history_entry(item) for item in manifest.history]):
        raise InstallationError("The operating grant or history differs from the protected manifest.")
    return native_schema, product_schema, state, carry


async def _lock_repair_schemas(
    connection, native_schema, product_schema, manifest: Manifest, task_queue: str,
) -> None:
    await connection.execute(text("SET LOCAL lock_timeout = '5s'"))
    await _lock(connection, native_schema, 726940, "native schema")
    await _lock(connection, product_schema, 726941, "product schema")
    await _lock(connection, product_schema, 726940, "product schema")
    actual = await actual_database_identity(connection)
    if actual != manifest.target.database_identity:
        raise InstallationError(
            "The target database actual identity differs from the pinned financial manifest target.",
        )
    if actual == manifest.document["source"]["database_identity"]:
        raise InstallationError(
            "The financial manifest source and target are the same actual database; "
            "a DSN alias is not a migration.",
        )
    await _schema_receipt_ready(connection, native_schema)
    await connection.execute(text(
        f'SELECT id FROM {_qualify(native_schema, ProductDrainState.__tablename__)} WHERE id=1 FOR SHARE'
    ))
    await require_untouched_bootstrap(connection, native_schema=native_schema, task_queue=task_queue)
    await connection.execute(text(
        f'LOCK TABLE {_qualify(native_schema, REQUESTS)}, {_qualify(native_schema, USAGE)}, '
        f'{_qualify(native_schema, RECEIPT)} IN SHARE ROW EXCLUSIVE MODE'
    ))


async def _protected_repair_receipt(connection, native_schema, manifest: Manifest, carry):
    receipt = (await connection.execute(text(
        f'SELECT * FROM {_qualify(native_schema, RECEIPT)} WHERE manifest_sha256=:manifest'
    ), {"manifest": manifest.raw_sha256})).mappings().one_or_none()
    if receipt is None:
        raise InstallationError("The original financial carry receipt is missing.")
    fields = _receipt_fields(manifest, carry["state_sha256"], receipt["imported_at"])
    if (dict(receipt) != {**fields, "receipt_sha256": sha256(fields)}
            or carry.get("db_receipt_sha256") != receipt["receipt_sha256"]):
        raise InstallationError("The original carry receipt does not match the protected manifest and state.")
    return receipt


async def _apply_repair_plan(
    connection, manifest: Manifest, native_schema, repairs, expected_plan_sha256: str | None,
    plan_sha256: str, carry: Mapping[str, Any],
) -> None:
    if expected_plan_sha256 is None:
        return
    if expected_plan_sha256 != plan_sha256:
        raise InstallationError("The financial recovery repair plan changed; inspect a new plan.")
    for repair in repairs:
        await connection.execute(text(
            f'UPDATE {_qualify(native_schema, REQUESTS)} '
            'SET recovery_attempts=:recovery_attempts, next_attempt_at=:next_attempt_at WHERE id=:id'
        ), repair)
    await bind_carried_request_membership(connection, manifest, native_schema)
    from .financial_carry import _verify_db_receipt_from_state

    await _verify_db_receipt_from_state(connection, carry, native_schema)
    compare_reference(await read_standing_budget(connection, manifest.grant.budget), manifest.reference)


async def repair_financial_recovery_metadata(
    engine: AsyncEngine, environment: Mapping[str, str], *, manifest: Manifest,
    target: TargetSchemas, installation_sha256: str, task_queue: str,
    expected_plan_sha256: str | None = None,
) -> dict[str, Any]:
    """Plan by default; apply only the exact plan under the operator's stopped window."""
    native_schema, product_schema, state, carry = _repair_installation_context(
        environment, manifest, target, installation_sha256,
    )
    async with engine.begin() as connection:
        await _lock_repair_schemas(connection, native_schema, product_schema, manifest, task_queue)
        receipt = await _protected_repair_receipt(connection, native_schema, manifest, carry)
        requests = await _db_rows(connection, native_schema, REQUESTS, REQUEST_COLUMNS)
        usage = await _db_rows(connection, native_schema, USAGE, USAGE_COLUMNS)
        repairs = scheduler_repairs(manifest, requests, usage)
        standing = await read_standing_budget(connection, manifest.grant.budget)
        compare_reference(standing, manifest.reference)
        plan = {
            "manifest_sha256": manifest.raw_sha256,
            "installation_sha256": installation_sha256,
            "db_receipt_sha256": receipt["receipt_sha256"],
            "carried_count": receipt["carried_count"],
            "carried_sha256": receipt["carried_sha256"],
            "before_requests_sha256": _row_hash(REQUEST_COLUMNS, requests),
            "before_usage_sha256": _row_hash(USAGE_COLUMNS, usage),
            "repair_count": len(repairs),
            "repair_sha256": sha256(repairs),
            "allowed_fields": sorted(SCHEDULER_FIELDS),
        }
        plan_sha256 = sha256(plan)
        await _apply_repair_plan(
            connection, manifest, native_schema, repairs, expected_plan_sha256, plan_sha256, carry,
        )
        if read_state(environment) != state or _state_sha256(environment) != installation_sha256:
            raise InstallationError("The protected installation state changed during the financial repair.")
    return {
        "financial_recovery_repair": "applied" if expected_plan_sha256 is not None else "planned",
        **plan, "plan_sha256": plan_sha256, "model_execution": "not_requested",
    }
