"""Fail-closed import of the drained financial owners into the fresh native schema.

One canonical installer path: validate every input without writing, import both
tables and the DB receipt in one transaction, then atomically add the protected
grant, history and carry receipt to installation.json. There is no adoption or
partial-repair path.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from .analytics import actual_cost
from .deployment_config import InstallationError, read_state, state_path, write_state
from .inference_budget import (
    InferenceBudget,
    OperatingInferenceGrant,
    grant_history_entry,
    read_grant_history,
    validate_grant_chain,
)
from .models import now
from .product_billing import exact_sum
from .product_inference import ProductInferenceRequest, read_standing_budget

REQUESTS = ProductInferenceRequest.__tablename__
USAGE = "taskonaut_inference_usage"
RECEIPT = "taskonaut_financial_carry_receipt"
CARRY_REQUESTS = "taskonaut_financial_carry_requests"
TARGET_DATABASE = "taskonaut"
TARGET_NATIVE = "taskonaut_native"

REQUEST_COLUMNS = (
    "id", "request_key", "logical_key", "session_id", "turn_id", "actor_id",
    "authority_version", "authority_root_id", "authority_id", "model", "gateway_scope",
    "key_hash", "status", "gateway_id", "cost_receipt_id", "receipt_key", "created_at",
    "finished_at", "cost_usd", "cost_source", "reserved_usd", "budget_digest",
    "recovery_attempts", "recovery_error", "next_attempt_at", "owner_pid", "owner_started",
)
USAGE_COLUMNS = (
    "id", "request_key", "session_id", "turn_id", "actor_id", "model", "response_model",
    "provider", "provider_request_id", "response_id", "provider_scope", "operation",
    "receipt_key", "created_at", "finished_at", "provider_timestamp", "input_tokens",
    "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "cost_usd", "cost_status", "cost_source", "status", "coverage_error",
    "graph_run_id", "authority_root_id", "authority_id", "graph_revision", "graph_digest",
    "graph_node_id", "graph_visit", "graph_policy_digest", "graph_effort",
)
SOURCE_KEYS = {
    "revision", "image", "exported_at", "database_schema", "native_schema",
    "grant_sha256", "grant_history_sha256",
}
REFERENCE_KEYS = {
    "settled_usd", "open_reservations_usd", "committed_usd", "unknown_dispatched_count",
    "excluded_subscription_requests", "coverage", "ceiling_usd", "since", "budget_digest",
}
TOTALS_KEYS = {"requests", "usage", "settled_usd", "reserved_usd"}


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical(value) if not isinstance(value, bytes) else value).hexdigest()


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        raise InstallationError(f"The financial manifest {label} is invalid.")
    if value in {"pg_catalog", "information_schema"}:
        raise InstallationError(f"The financial manifest {label} is invalid.")
    return value


def _decimal(value: Any, label: str) -> Decimal:
    if not isinstance(value, str) or len(value) > 100:
        raise InstallationError(f"The financial manifest {label} is not a canonical money string.")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise InstallationError(f"The financial manifest {label} is not a canonical money string.") from None
    if not number.is_finite() or number < 0 or number.adjusted() > 30:
        raise InstallationError(f"The financial manifest {label} is not a canonical money string.")
    return number


def _money_or_none(value: Any, label: str) -> Decimal | None:
    return None if value is None else _decimal(value, label)


def _row_hash(columns: tuple[str, ...], rows: list[list[Any]]) -> str:
    ordered = sorted(rows, key=lambda row: str(row[0]))
    return sha256({"columns": list(columns), "rows": ordered})


def _row_dicts(columns: tuple[str, ...], rows: list[list[Any]], label: str) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise InstallationError(f"The financial manifest {label} row shape is invalid.")
        result.append(dict(zip(columns, row)))
    return result


def _check_keys(rows: list[dict[str, Any]], key: str, label: str, *, nullable: bool) -> None:
    seen = set()
    for row in rows:
        value = row[key]
        if value is None and nullable:
            continue
        if not isinstance(value, str) or not value or value in seen:
            raise InstallationError(f"The financial manifest {label} has a duplicate or invalid {key}.")
        seen.add(value)


def _check_columns(actual: Any, expected: tuple[str, ...], label: str) -> None:
    if actual != list(expected):
        raise InstallationError(f"The financial manifest {label} columns are not the reviewed set.")


@dataclass(frozen=True)
class Manifest:
    document: dict[str, Any]
    raw_sha256: str
    grant: OperatingInferenceGrant
    history: list[OperatingInferenceGrant]
    requests: list[dict[str, Any]]
    usage: list[dict[str, Any]]
    reference: dict[str, Any]
    totals: dict[str, Any]


def load_manifest(path: str, expected_sha256: str) -> tuple[Manifest, str]:
    try:
        raw = Path(path).read_bytes()
    except OSError:
        raise InstallationError("The financial manifest is unavailable.") from None
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise InstallationError("The financial manifest does not match its pinned digest.")
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        raise InstallationError("The financial manifest is not canonical JSON.") from None
    if canonical(document) + b"\n" == raw:
        pass
    elif canonical(document) != raw:
        raise InstallationError("The financial manifest is not canonical JSON.")
    return validate_document(document, digest), digest


def validate_document(document: dict[str, Any], raw_sha256: str) -> Manifest:
    if not isinstance(document, dict) or set(document) != {
        "version", "source", "target", "grant", "grant_history", "reference", "tables", "totals",
    } or document.get("version") != 1:
        raise InstallationError("The financial manifest v1 shape is invalid.")
    source = document["source"]
    target = document["target"]
    if not isinstance(source, dict) or set(source) != SOURCE_KEYS:
        raise InstallationError("The financial manifest source identity is invalid.")
    if not isinstance(target, dict) or set(target) != {"database_schema", "native_schema"}:
        raise InstallationError("The financial manifest target identity is invalid.")
    source_schema = _identifier(source["database_schema"], "source database schema")
    source_native = _identifier(source["native_schema"], "source native schema")
    if source_schema == source_native:
        raise InstallationError("The financial manifest source schemas must be distinct.")
    if target != {"database_schema": TARGET_DATABASE, "native_schema": TARGET_NATIVE}:
        raise InstallationError("The financial manifest target identity is not the fresh canonical pair.")
    if (source_schema, source_native) == (TARGET_DATABASE, TARGET_NATIVE):
        raise InstallationError("The financial manifest must record the real drained source schemas, not the target.")
    if not re.fullmatch(r"[0-9a-f]{40}", source.get("revision", "")) or not re.fullmatch(
        r"[^\s@]+@sha256:[0-9a-f]{64}", source.get("image", ""),
    ):
        raise InstallationError("The financial manifest source image/revision is invalid.")
    try:
        datetime.fromisoformat(source["exported_at"])
    except (ValueError, TypeError):
        raise InstallationError("The financial manifest export time is invalid.") from None
    if not re.fullmatch(r"[0-9a-f]{64}", source.get("grant_sha256", "")) or not re.fullmatch(
        r"[0-9a-f]{64}", source.get("grant_history_sha256", ""),
    ):
        raise InstallationError("The financial manifest grant pins are invalid.")
    try:
        grant = OperatingInferenceGrant.model_validate(document["grant"])
        history = read_grant_history(document["grant_history"])
        validate_grant_chain([*history, grant])
    except (ValueError, TypeError):
        raise InstallationError("The financial manifest grant chain is invalid.") from None
    if grant.canonical_sha256 != source["grant_sha256"]:
        raise InstallationError("The financial manifest grant hash does not match its exported pin.")
    if sha256([grant_history_entry(item) for item in history]) != source["grant_history_sha256"]:
        raise InstallationError("The financial manifest grant history hash does not match its exported pin.")
    reference = document["reference"]
    if not isinstance(reference, dict) or set(reference) != REFERENCE_KEYS:
        raise InstallationError("The financial manifest reference projection is invalid.")
    tables = document["tables"]
    if not isinstance(tables, dict) or set(tables) != {REQUESTS, USAGE}:
        raise InstallationError("The financial manifest table set is invalid.")
    if not isinstance(tables[REQUESTS], dict) or set(tables[REQUESTS]) != {"columns", "rows"}:
        raise InstallationError("The financial manifest request table is invalid.")
    if not isinstance(tables[USAGE], dict) or set(tables[USAGE]) != {"columns", "rows"}:
        raise InstallationError("The financial manifest usage table is invalid.")
    _check_columns(tables[REQUESTS]["columns"], REQUEST_COLUMNS, "requests")
    _check_columns(tables[USAGE]["columns"], USAGE_COLUMNS, "usage")
    if not isinstance(tables[REQUESTS]["rows"], list) or not isinstance(tables[USAGE]["rows"], list):
        raise InstallationError("The financial manifest row sets are invalid.")
    requests = _row_dicts(REQUEST_COLUMNS, tables[REQUESTS]["rows"], "requests")
    usage = _row_dicts(USAGE_COLUMNS, tables[USAGE]["rows"], "usage")
    _check_keys(requests, "id", "requests", nullable=False)
    _check_keys(requests, "request_key", "requests", nullable=False)
    _check_keys(requests, "receipt_key", "requests", nullable=True)
    _check_keys(usage, "id", "usage", nullable=False)
    _check_keys(usage, "request_key", "usage", nullable=False)
    _check_keys(usage, "receipt_key", "usage", nullable=True)
    if any(row["status"] == "dispatching" for row in requests):
        raise InstallationError("The financial manifest contains a dispatching request; drain the source fully.")
    for row in requests:
        for name in ("cost_usd", "reserved_usd"):
            _money_or_none(row[name], f"requests.{name}")
    for row in usage:
        _money_or_none(row["cost_usd"], "usage.cost_usd")
    totals = document["totals"]
    if not isinstance(totals, dict) or set(totals) != TOTALS_KEYS:
        raise InstallationError("The financial manifest totals are invalid.")
    if totals["requests"] != len(requests) or totals["usage"] != len(usage):
        raise InstallationError("The financial manifest totals do not match its row counts.")
    computed = expected_reference(grant, requests, usage)
    for key in (
        "settled_usd", "open_reservations_usd", "committed_usd", "unknown_dispatched_count",
        "excluded_subscription_requests", "coverage",
    ):
        if str(reference[key]) != str(computed[key]):
            raise InstallationError(f"The financial manifest reference projection differs at {key}.")
    if Decimal(reference["ceiling_usd"]) != grant.budget.max_cost_usd:
        raise InstallationError("The financial manifest reference ceiling differs from the grant.")
    try:
        if datetime.fromisoformat(reference["since"]) != grant.budget.since:
            raise ValueError
    except (ValueError, TypeError):
        raise InstallationError("The financial manifest reference since differs from the grant.") from None
    if reference["budget_digest"] != grant.budget_digest:
        raise InstallationError("The financial manifest reference budget digest differs from the grant.")
    if Decimal(totals["settled_usd"]) != Decimal(computed["settled_usd"]) or Decimal(
        totals["reserved_usd"],
    ) != Decimal(computed["open_reservations_usd"]):
        raise InstallationError("The financial manifest totals do not match its rows.")
    return Manifest(
        document=document, raw_sha256=raw_sha256, grant=grant, history=history,
        requests=requests, usage=usage, reference=reference, totals=totals,
    )


def expected_reference(
    grant: OperatingInferenceGrant, requests: list[dict[str, Any]], usage: list[dict[str, Any]],
) -> dict[str, Any]:
    from .inference_routes import SUBSCRIPTION_GATEWAY_SCOPE

    indexed = {}
    for row in usage:
        if row["provider"] == "openai_subscription" and row["provider_scope"] == SUBSCRIPTION_GATEWAY_SCOPE:
            indexed[(row["id"], row["request_key"], row["session_id"], row["turn_id"],
                     row["actor_id"], row["model"], row["provider_scope"])] = True
    settled: list[Decimal] = []
    reservations: list[Decimal] = []
    unknown = 0
    excluded = 0
    for row in requests:
        if row["status"] == "not_dispatched":
            continue
        if grant.budget.since is not None:
            try:
                created = datetime.fromisoformat(row["created_at"])
                if created.tzinfo is None or created.utcoffset() is None or created < grant.budget.since:
                    continue
            except (TypeError, ValueError):
                unknown += 1
                continue
        if (row["id"], row["request_key"], row["session_id"], row["turn_id"],
                row["actor_id"], row["model"], row["gateway_scope"]) in indexed:
            excluded += 1
            continue
        actual = actual_cost(row["cost_usd"], "actual", row["cost_source"])
        hold = actual_cost(row["reserved_usd"], "actual", "reservation")
        if actual is not None:
            settled.append(actual)
        elif hold is not None and hold > 0:
            reservations.append(hold)
        else:
            unknown += 1
    settled_total = exact_sum(settled) or Decimal(0)
    held_total = exact_sum(reservations) or Decimal(0)
    committed = exact_sum((settled_total, held_total)) or Decimal(0)
    return {
        "settled_usd": str(settled_total), "open_reservations_usd": str(held_total),
        "committed_usd": str(committed), "unknown_dispatched_count": unknown,
        "excluded_subscription_requests": excluded,
        "coverage": "incomplete" if unknown else "complete",
        "ceiling_usd": str(grant.budget.max_cost_usd),
        "since": grant.budget.since.isoformat() if grant.budget.since else None,
        "budget_digest": grant.budget_digest,
    }


def _receipt_fields(manifest: Manifest, state_sha256: str, imported_at: str) -> dict[str, Any]:
    source = manifest.document["source"]
    return {
        "manifest_sha256": manifest.raw_sha256,
        "state_sha256": state_sha256,
        "source_revision": source["revision"],
        "source_image": source["image"],
        "source_database_schema": source["database_schema"],
        "source_native_schema": source["native_schema"],
        "target_database_schema": TARGET_DATABASE,
        "target_native_schema": TARGET_NATIVE,
        "requests_count": len(manifest.requests),
        "usage_count": len(manifest.usage),
        "requests_sha256": _row_hash(REQUEST_COLUMNS, [
            [row[name] for name in REQUEST_COLUMNS] for row in manifest.requests
        ]),
        "usage_sha256": _row_hash(USAGE_COLUMNS, [
            [row[name] for name in USAGE_COLUMNS] for row in manifest.usage
        ]),
        "settled_usd": manifest.totals["settled_usd"],
        "reserved_usd": manifest.totals["reserved_usd"],
        "reference_json": json.dumps(manifest.reference, sort_keys=True),
        "imported_at": imported_at,
    }


def _state_sha256(environment: Mapping[str, str]) -> str:
    return hashlib.sha256(state_path(environment).read_bytes()).hexdigest()


def _preflight(state: dict | None, environment: Mapping[str, str], manifest: Manifest, state_sha256: str) -> None:
    if state is None or state["phase"] != "initialized" or not state.get("activation_pending"):
        raise InstallationError("Financial carry requires the initialized, preactivation installation state.")
    if (state.get("product_schema"), state.get("native_schema")) != (TARGET_DATABASE, TARGET_NATIVE):
        raise InstallationError("Financial carry requires the canonical taskonaut/taskonaut_native installation.")
    if state.get("upgrade"):
        raise InstallationError("Complete the pending maintenance upgrade before financial carry.")
    if (state_path(environment).parent / "ingress" / "ready").exists():
        raise InstallationError("Ingress is already open; financial carry requires a closed installation.")
    existing = state.get("financial_carry_receipt")
    if existing is not None:
        if (not isinstance(existing, dict) or existing.get("manifest_sha256") != manifest.raw_sha256
                or existing.get("state_sha256") != state_sha256):
            raise InstallationError("A different financial carry receipt already exists.")
    elif _state_sha256(environment) != state_sha256:
        raise InstallationError("The protected installation state does not match its pinned digest.")
    if state.get("operating_inference_grant") is not None and existing is None:
        raise InstallationError("An operating grant exists without its financial carry receipt.")


async def _schema_receipt_ready(connection, native_schema: str) -> None:
    version = await connection.scalar(text(
        f'SELECT version FROM "{native_schema}".taskonaut_schema_versions'
    ))
    if version != "taskonaut-baseline-v1":
        raise InstallationError("The native schema is not the fresh v1 baseline.")


async def _tables_empty(connection, native_schema: str) -> None:
    for table in (REQUESTS, USAGE):
        populated = await connection.scalar(text(f'SELECT EXISTS (SELECT 1 FROM "{native_schema}"."{table}")'))
        if populated:
            raise InstallationError("The fresh financial tables are not empty; no partial adoption is allowed.")


async def _lock(connection, schema: str, key: int, label: str) -> None:
    acquired = await connection.scalar(text(
        "SELECT pg_try_advisory_xact_lock(:key, CAST(CAST(:schema AS regnamespace) AS oid)::int)"
    ), {"key": key, "schema": schema})
    if acquired is not True:
        raise InstallationError(f"The {label} still has an active writer; stop it before financial carry.")


async def _db_rows(connection, schema: str, table: str, columns: tuple[str, ...]) -> list[list[Any]]:
    selected = ",".join(f'"{name}"' for name in columns)
    result = await connection.execute(text(
        f'SELECT {selected} FROM "{schema}"."{table}" ORDER BY "{columns[0]}"'
    ))
    return [list(row) for row in result]


async def _carried_request_ids(connection, schema: str, manifest: Manifest | None = None) -> frozenset[str]:
    # Snapshot rows bind the membership to the original receipt's full request hash,
    # without hashing the live ledger after native requests have been added.
    error = "Financial carry request membership is missing or invalid; recovery is blocked."
    try:
        exists = await connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"),
                                         {"name": f'"{schema}"."{RECEIPT}"'})
        membership_exists = await connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"),
                                                    {"name": f'"{schema}"."{CARRY_REQUESTS}"'})
        if not exists:
            if membership_exists:
                raise InstallationError(error)
            return frozenset()
        if not membership_exists:
            raise InstallationError(error)
        table_name = f'"{schema}"."{CARRY_REQUESTS}"'
        columns = (await connection.execute(text(
            "SELECT attname, format_type(atttypid, atttypmod), attnotnull FROM pg_attribute "
            "WHERE attrelid=to_regclass(:name) AND attnum > 0 AND NOT attisdropped ORDER BY attnum"
        ), {"name": table_name})).all()
        if [tuple(column) for column in columns] != [
            ("request_id", "text", True), ("request_key", "text", True),
            ("manifest_sha256", "text", True), ("request_json", "text", True),
        ]:
            raise InstallationError(error)
        constraints = (await connection.execute(text(
            "SELECT CAST(contype AS text), pg_get_constraintdef(oid), confrelid = to_regclass(:receipt) "
            "FROM pg_constraint WHERE conrelid=to_regclass(:name)"
        ), {"name": table_name, "receipt": f'"{schema}"."{RECEIPT}"'})).all()
        definitions = {(kind, definition, references) for kind, definition, references in constraints}
        if (not any(kind == "p" and definition == "PRIMARY KEY (request_id)" for kind, definition, _ in definitions)
                or not any(kind == "u" and definition == "UNIQUE (request_key)" for kind, definition, _ in definitions)
                or not any(kind == "f" and references and definition.startswith("FOREIGN KEY (manifest_sha256) ")
                           and definition.endswith("(manifest_sha256)") for kind, definition, references in definitions)):
            raise InstallationError(error)
        receipts = (await connection.execute(text(f'SELECT * FROM "{schema}"."{RECEIPT}"'))).mappings().all()
        if len(receipts) != 1:
            raise InstallationError(error)
        receipt = dict(receipts[0])
        if receipt.get("receipt_sha256") != sha256({k: v for k, v in receipt.items() if k != "receipt_sha256"}):
            raise InstallationError(error)
        entries = (await connection.execute(text(
            f'SELECT request_id, request_key, manifest_sha256, request_json FROM "{schema}"."{CARRY_REQUESTS}"'
        ))).all()
        rows = []
        ids, keys = set(), set()
        for request_id, request_key, digest, request_json in entries:
            row = json.loads(request_json)
            if (not isinstance(row, list) or len(row) != len(REQUEST_COLUMNS)
                    or not isinstance(request_id, str) or not request_id
                    or not isinstance(request_key, str) or not request_key
                    or row[0] != request_id or row[1] != request_key
                    or request_id in ids or request_key in keys or digest != receipt["manifest_sha256"]):
                raise InstallationError(error)
            ids.add(request_id)
            keys.add(request_key)
            rows.append(row)
        if len(rows) != receipt["requests_count"] or _row_hash(REQUEST_COLUMNS, rows) != receipt["requests_sha256"]:
            raise InstallationError(error)
        if manifest is not None:
            expected = [[row[name] for name in REQUEST_COLUMNS] for row in manifest.requests]
            if (receipt["manifest_sha256"] != manifest.raw_sha256
                    or sorted(rows, key=lambda row: row[0]) != sorted(expected, key=lambda row: row[0])):
                raise InstallationError(error)
        return frozenset(ids)
    except (SQLAlchemyError, KeyError, TypeError, ValueError):
        raise InstallationError(error) from None


async def carried_request_ids(connection) -> frozenset[str]:
    """Return receipt-bound imported IDs in the connection's native schema."""
    schema = await connection.scalar(text("SELECT current_schema()"))
    if not isinstance(schema, str):
        raise InstallationError("Financial carry request membership is missing or invalid; recovery is blocked.")
    # PostgreSQL identifiers can contain quotes; escape the server-provided name.
    return await _carried_request_ids(connection, schema.replace('"', '""'))


async def bind_carried_request_membership(connection, manifest: Manifest) -> None:
    """Bind verified original request rows to their existing receipt in this transaction."""
    exists = await connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"),
                                     {"name": f'"{TARGET_NATIVE}"."{CARRY_REQUESTS}"'})
    if exists:
        await _carried_request_ids(connection, TARGET_NATIVE, manifest)
        return
    row = (await connection.execute(text(
        f'SELECT * FROM "{TARGET_NATIVE}"."{RECEIPT}" WHERE manifest_sha256=:manifest'
    ), {"manifest": manifest.raw_sha256})).mappings().one_or_none()
    expected_rows = [[request[name] for name in REQUEST_COLUMNS] for request in manifest.requests]
    actual_rows = await _db_rows(connection, TARGET_NATIVE, REQUESTS, REQUEST_COLUMNS)
    if (row is None or row["receipt_sha256"] != sha256({k: v for k, v in dict(row).items() if k != "receipt_sha256"})
            or row["requests_count"] != len(expected_rows)
            or row["requests_sha256"] != _row_hash(REQUEST_COLUMNS, expected_rows)
            or _row_hash(REQUEST_COLUMNS, actual_rows) != row["requests_sha256"]
            or len(actual_rows) != len(expected_rows)):
        raise InstallationError("Financial carry request membership is missing or invalid; recovery is blocked.")
    await connection.execute(text(
        f'CREATE TABLE "{TARGET_NATIVE}"."{CARRY_REQUESTS}" ('
        'request_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, '
        f'manifest_sha256 TEXT NOT NULL REFERENCES "{TARGET_NATIVE}"."{RECEIPT}" (manifest_sha256), '
        'request_json TEXT NOT NULL)'
    ))
    if manifest.requests:
        await connection.execute(text(
            f'INSERT INTO "{TARGET_NATIVE}"."{CARRY_REQUESTS}" '
            '(request_id, request_key, manifest_sha256, request_json) '
            'VALUES (:request_id, :request_key, :manifest_sha256, :request_json)'
        ), [{"request_id": request["id"], "request_key": request["request_key"],
             "manifest_sha256": manifest.raw_sha256,
             "request_json": canonical([request[name] for name in REQUEST_COLUMNS]).decode()}
            for request in manifest.requests])
    await _carried_request_ids(connection, TARGET_NATIVE, manifest)


async def _verify_db_receipt(connection, manifest: Manifest, state_sha256: str, imported_at: str) -> None:
    row = (await connection.execute(text(
        f'SELECT * FROM "{TARGET_NATIVE}"."{RECEIPT}" WHERE manifest_sha256=:manifest'
    ), {"manifest": manifest.raw_sha256})).mappings().one_or_none()
    if row is None:
        raise InstallationError("The committed financial carry receipt is missing.")
    expected = sha256({key: value for key, value in dict(row).items() if key != "receipt_sha256"})
    if row["receipt_sha256"] != expected or row["state_sha256"] != state_sha256:
        raise InstallationError("The committed financial carry receipt differs from this manifest/state.")
    await _carried_request_ids(connection, TARGET_NATIVE, manifest)
    rows = await _db_rows(connection, TARGET_NATIVE, REQUESTS, REQUEST_COLUMNS)
    if _row_hash(REQUEST_COLUMNS, rows) != row["requests_sha256"] or len(rows) != row["requests_count"]:
        raise InstallationError("The imported request rows do not match their receipt.")
    usage = await _db_rows(connection, TARGET_NATIVE, USAGE, USAGE_COLUMNS)
    if _row_hash(USAGE_COLUMNS, usage) != row["usage_sha256"] or len(usage) != row["usage_count"]:
        raise InstallationError("The imported usage rows do not match their receipt.")


async def install_financial_state(
    engine: AsyncEngine, environment: Mapping[str, str], *, manifest: Manifest, state_sha256: str,
) -> dict[str, Any]:
    state = read_state(environment)
    _preflight(state, environment, manifest, state_sha256)
    assert state is not None
    async with engine.begin() as connection:
        await _lock(connection, TARGET_NATIVE, 726940, "native schema")
        await _lock(connection, TARGET_DATABASE, 726941, "product schema")
        await _lock(connection, TARGET_DATABASE, 726940, "product schema")
        await _schema_receipt_ready(connection, TARGET_NATIVE)
        receipt_table = await connection.scalar(text(
            "SELECT to_regclass(:name) IS NOT NULL"
        ), {"name": f'"{TARGET_NATIVE}"."{RECEIPT}"'})
        existing = None
        if receipt_table:
            existing = await connection.scalar(text(
                f'SELECT manifest_sha256 FROM "{TARGET_NATIVE}"."{RECEIPT}" WHERE manifest_sha256=:manifest'
            ), {"manifest": manifest.raw_sha256})
        if existing is not None:
            await _verify_db_receipt(connection, manifest, state_sha256, "")
        else:
            await _tables_empty(connection, TARGET_NATIVE)
            await connection.execute(text(
                f'CREATE TABLE "{TARGET_NATIVE}"."{RECEIPT}" ('
                "manifest_sha256 TEXT PRIMARY KEY, state_sha256 TEXT NOT NULL, source_revision TEXT NOT NULL, "
                "source_image TEXT NOT NULL, source_database_schema TEXT NOT NULL, source_native_schema TEXT NOT NULL, "
                "target_database_schema TEXT NOT NULL, target_native_schema TEXT NOT NULL, "
                "requests_count INTEGER NOT NULL, usage_count INTEGER NOT NULL, "
                "requests_sha256 TEXT NOT NULL, usage_sha256 TEXT NOT NULL, "
                "settled_usd TEXT NOT NULL, reserved_usd TEXT NOT NULL, reference_json TEXT NOT NULL, "
                "receipt_sha256 TEXT NOT NULL, imported_at TEXT NOT NULL)"
            ))
            for table, columns, rows in (
                (REQUESTS, REQUEST_COLUMNS, manifest.requests),
                (USAGE, USAGE_COLUMNS, manifest.usage),
            ):
                if not rows:
                    continue
                names = ",".join(f'"{name}"' for name in columns)
                placeholders = ",".join(f":v{index}" for index in range(len(columns)))
                await connection.execute(text(
                    f'INSERT INTO "{TARGET_NATIVE}"."{table}" ({names}) VALUES ({placeholders})'
                ), [{f"v{index}": row[name] for index, name in enumerate(columns)} for row in rows])
            imported_at = now()
            fields = _receipt_fields(manifest, state_sha256, imported_at)
            receipt_sha = sha256(fields)
            await connection.execute(text(
                f'INSERT INTO "{TARGET_NATIVE}"."{RECEIPT}" VALUES ('
                ":manifest_sha256, :state_sha256, :source_revision, :source_image, :source_database_schema, "
                ":source_native_schema, :target_database_schema, :target_native_schema, :requests_count, "
                ":usage_count, :requests_sha256, :usage_sha256, :settled_usd, :reserved_usd, "
                ":reference_json, :receipt_sha256, :imported_at)"
            ), {**fields, "receipt_sha256": receipt_sha})
            await bind_carried_request_membership(connection, manifest)
        receipt = (await connection.execute(text(
            f'SELECT * FROM "{TARGET_NATIVE}"."{RECEIPT}" WHERE manifest_sha256=:manifest'
        ), {"manifest": manifest.raw_sha256})).mappings().one()
        if receipt["receipt_sha256"] != sha256({key: value for key, value in dict(receipt).items()
                                                if key != "receipt_sha256"}):
            raise InstallationError("The financial carry receipt hash is invalid.")
        await connection.execute(text(f'SET LOCAL search_path TO "{TARGET_NATIVE}", pg_catalog'))
        standing = await read_standing_budget(connection, manifest.grant.budget)
        compare_reference(standing, manifest.reference)
    carry = {
        "version": 1, "manifest_sha256": manifest.raw_sha256, "state_sha256": state_sha256,
        "db_receipt_sha256": receipt["receipt_sha256"],
        "source": dict(manifest.document["source"]), "target": dict(manifest.document["target"]),
        "requests": {"count": receipt["requests_count"], "sha256": receipt["requests_sha256"]},
        "usage": {"count": receipt["usage_count"], "sha256": receipt["usage_sha256"]},
        "totals": dict(manifest.totals), "reference": dict(manifest.reference),
        "imported_at": receipt["imported_at"],
    }
    candidate = {
        **state,
        "operating_inference_grant": manifest.grant.model_dump(mode="json"),
        "operating_inference_grant_history": [grant_history_entry(item) for item in manifest.history],
        "financial_carry_receipt": carry,
    }
    write_state(environment, candidate)
    return {"financial_carry": "already_carried" if state.get("financial_carry_receipt") else "installed",
            "manifest_sha256": manifest.raw_sha256, "db_receipt_sha256": receipt["receipt_sha256"]}


async def verify_activation_carry(engine: AsyncEngine, state: dict, budget: InferenceBudget) -> None:
    carry = state.get("financial_carry_receipt")
    grant = state.get("operating_inference_grant")
    if grant is None:
        if carry is not None:
            raise InstallationError("A financial carry receipt exists without the protected operating grant.")
        return
    if not isinstance(carry, dict) or not isinstance(grant, dict):
        raise InstallationError("An operating grant exists without its financial carry receipt.")
    try:
        current = OperatingInferenceGrant.model_validate(grant)
        history = read_grant_history(state.get("operating_inference_grant_history"))
        validate_grant_chain([*history, current])
    except (ValueError, TypeError):
        raise InstallationError("The protected operating grant chain is invalid.") from None
    if carry.get("manifest_sha256") is None or carry.get("db_receipt_sha256") is None:
        raise InstallationError("The protected financial carry receipt is incomplete.")
    async with engine.connect() as connection:
        await _verify_db_receipt_from_state(connection, carry)
        await connection.execute(text(f'SET LOCAL search_path TO "{TARGET_NATIVE}", pg_catalog'))
        standing = await read_standing_budget(connection, budget)
        compare_reference(standing, carry["reference"])


def compare_reference(standing, reference: Mapping[str, Any]) -> None:
    actual = {
        "settled_usd": str(standing.settled_usd),
        "open_reservations_usd": str(standing.open_reservations_usd),
        "committed_usd": str(standing.committed_usd),
        "unknown_dispatched_count": standing.unknown_dispatched_count,
        "excluded_subscription_requests": standing.excluded_subscription_requests,
        "coverage": standing.coverage,
        "ceiling_usd": str(standing.ceiling_usd),
        "since": standing.since.isoformat() if standing.since is not None else None,
        "budget_digest": standing.budget_digest,
    }
    if actual != dict(reference):
        raise InstallationError("The standing budget projection differs from the financial carry receipt.")


async def _verify_db_receipt_from_state(connection, carry: dict[str, Any]) -> None:
    row = (await connection.execute(text(
        f'SELECT * FROM "{TARGET_NATIVE}"."{RECEIPT}" WHERE manifest_sha256=:manifest'
    ), {"manifest": carry["manifest_sha256"]})).mappings().one_or_none()
    if row is None or row["receipt_sha256"] != carry.get("db_receipt_sha256"):
        raise InstallationError("The committed financial carry receipt is missing or changed.")
    payload = {key: value for key, value in dict(row).items() if key != "receipt_sha256"}
    if row["receipt_sha256"] != sha256(payload):
        raise InstallationError("The committed financial carry receipt hash is invalid.")
    await _carried_request_ids(connection, TARGET_NATIVE)
    if (row["requests_count"] != carry["requests"]["count"] or row["usage_count"] != carry["usage"]["count"]
            or row["requests_sha256"] != carry["requests"]["sha256"]
            or row["usage_sha256"] != carry["usage"]["sha256"]):
        raise InstallationError("The imported row counts or hashes changed.")
    requests = await _db_rows(connection, TARGET_NATIVE, REQUESTS, REQUEST_COLUMNS)
    usage = await _db_rows(connection, TARGET_NATIVE, USAGE, USAGE_COLUMNS)
    if _row_hash(REQUEST_COLUMNS, requests) != carry["requests"]["sha256"] or _row_hash(
        USAGE_COLUMNS, usage,
    ) != carry["usage"]["sha256"]:
        raise InstallationError("The imported financial rows no longer match the carry receipt.")
