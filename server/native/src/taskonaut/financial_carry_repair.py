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
    TARGET_DATABASE,
    TARGET_NATIVE,
    USAGE,
    USAGE_COLUMNS,
    Manifest,
    _db_rows,
    _lock,
    _preflight,
    _receipt_fields,
    _row_hash,
    _schema_receipt_ready,
    _state_sha256,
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
    expected = {row["id"]: row for row in manifest.requests}
    actual = [dict(zip(REQUEST_COLUMNS, row, strict=True)) for row in requests]
    if len(actual) != len(expected) or {row["id"] for row in actual} != set(expected):
        raise InstallationError("The carried request membership differs from the protected manifest.")
    if _row_hash(USAGE_COLUMNS, usage) != _row_hash(
        USAGE_COLUMNS, [[row[key] for key in USAGE_COLUMNS] for row in manifest.usage],
    ):
        raise InstallationError("The carried usage rows differ from the protected manifest.")
    repairs = []
    for row in actual:
        original = expected[row["id"]]
        changed = {key for key in REQUEST_COLUMNS if row[key] != original[key]}
        if changed - SCHEDULER_FIELDS:
            raise InstallationError("A carried request differs outside recovery-scheduler metadata.")
        if changed:
            if (type(row["recovery_attempts"]) is not int
                    or row["recovery_attempts"] < original["recovery_attempts"]):
                raise InstallationError("The carried recovery attempt counter is inconsistent.")
            repairs.append({"id": row["id"], **{key: original[key] for key in SCHEDULER_FIELDS}})
    return sorted(repairs, key=lambda row: row["id"])


async def repair_financial_recovery_metadata(
    engine: AsyncEngine, environment: Mapping[str, str], *, manifest: Manifest,
    installation_sha256: str, task_queue: str, expected_plan_sha256: str | None = None,
) -> dict[str, Any]:
    """Plan by default; apply only the exact plan under the operator's stopped window."""
    state = read_state(environment)
    if (not state or not isinstance(state.get("financial_carry_receipt"), dict)
            or _state_sha256(environment) != installation_sha256):
        raise InstallationError("The protected installation state differs from its repair pin.")
    carry = state["financial_carry_receipt"]
    _preflight(state, environment, manifest, carry.get("state_sha256", ""))
    if (state.get("operating_inference_grant") != manifest.grant.model_dump(mode="json")
            or state.get("operating_inference_grant_history") != [grant_history_entry(item) for item in manifest.history]):
        raise InstallationError("The operating grant or history differs from the protected manifest.")
    async with engine.begin() as connection:
        await connection.execute(text("SET LOCAL lock_timeout = '5s'"))
        await _lock(connection, TARGET_NATIVE, 726940, "native schema")
        await _lock(connection, TARGET_DATABASE, 726941, "product schema")
        await _lock(connection, TARGET_DATABASE, 726940, "product schema")
        await _schema_receipt_ready(connection, TARGET_NATIVE)
        await connection.execute(text(
            f'SELECT id FROM "{TARGET_NATIVE}"."{ProductDrainState.__tablename__}" WHERE id=1 FOR SHARE'
        ))
        await require_untouched_bootstrap(connection, native_schema=TARGET_NATIVE, task_queue=task_queue)
        await connection.execute(text(
            f'LOCK TABLE "{TARGET_NATIVE}"."{REQUESTS}", "{TARGET_NATIVE}"."{USAGE}", '
            f'"{TARGET_NATIVE}"."{RECEIPT}" IN SHARE ROW EXCLUSIVE MODE'
        ))
        receipt = (await connection.execute(text(
            f'SELECT * FROM "{TARGET_NATIVE}"."{RECEIPT}" WHERE manifest_sha256=:manifest'
        ), {"manifest": manifest.raw_sha256})).mappings().one_or_none()
        if receipt is None:
            raise InstallationError("The original financial carry receipt is missing.")
        fields = _receipt_fields(manifest, carry["state_sha256"], receipt["imported_at"])
        if (dict(receipt) != {**fields, "receipt_sha256": sha256(fields)}
                or carry.get("db_receipt_sha256") != receipt["receipt_sha256"]):
            raise InstallationError("The original carry receipt does not match the protected manifest and state.")
        requests = await _db_rows(connection, TARGET_NATIVE, REQUESTS, REQUEST_COLUMNS)
        usage = await _db_rows(connection, TARGET_NATIVE, USAGE, USAGE_COLUMNS)
        repairs = scheduler_repairs(manifest, requests, usage)
        standing = await read_standing_budget(connection, manifest.grant.budget)
        compare_reference(standing, manifest.reference)
        plan = {
            "manifest_sha256": manifest.raw_sha256,
            "installation_sha256": installation_sha256,
            "db_receipt_sha256": receipt["receipt_sha256"],
            "before_requests_sha256": _row_hash(REQUEST_COLUMNS, requests),
            "before_usage_sha256": _row_hash(USAGE_COLUMNS, usage),
            "repair_count": len(repairs),
            "repair_sha256": sha256(repairs),
            "allowed_fields": sorted(SCHEDULER_FIELDS),
        }
        plan_sha256 = sha256(plan)
        if expected_plan_sha256 is not None:
            if expected_plan_sha256 != plan_sha256:
                raise InstallationError("The financial recovery repair plan changed; inspect a new plan.")
            for repair in repairs:
                await connection.execute(text(
                    f'UPDATE "{TARGET_NATIVE}"."{REQUESTS}" '
                    'SET recovery_attempts=:recovery_attempts, next_attempt_at=:next_attempt_at WHERE id=:id'
                ), repair)
            from .financial_carry import _verify_db_receipt_from_state, bind_carried_request_membership

            await bind_carried_request_membership(connection, manifest)
            await _verify_db_receipt_from_state(connection, carry)
            compare_reference(await read_standing_budget(connection, manifest.grant.budget), manifest.reference)
        if read_state(environment) != state or _state_sha256(environment) != installation_sha256:
            raise InstallationError("The protected installation state changed during the financial repair.")
    return {
        "financial_recovery_repair": "applied" if expected_plan_sha256 is not None else "planned",
        **plan, "plan_sha256": plan_sha256, "model_execution": "not_requested",
    }
