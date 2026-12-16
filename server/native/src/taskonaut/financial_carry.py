"""Fail-closed import of the drained financial owners into the fresh native schema.

One canonical installer path: validate the whole ledger and the source-validated
carried subset without writing, import both tables and the DB receipt in one
transaction, then atomically add the protected grant, history and carry receipt
to installation.json. There is no adoption or partial-repair path.

Only the carried subset remains historical after activation. Native requests that
were already present in the exported ledger keep their ordinary recovery and
settlement semantics.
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
from .deployment_config import InstallationError, fresh_schema_names, read_state, state_path, write_state
from .inference_budget import (
    InferenceBudget,
    OperatingInferenceGrant,
    grant_history_entry,
    read_grant_history,
    validate_grant_chain,
)
from .models import now
from .product_billing import exact_sum
from .product_inference import (
    ProductInferenceRequest,
    excluded_ledger_attempt,
    ledger_settled_cost,
    read_standing_budget,
)

REQUESTS = ProductInferenceRequest.__tablename__
USAGE = "taskonaut_inference_usage"
RECEIPT = "taskonaut_financial_carry_receipt"
CARRY_REQUESTS = "taskonaut_financial_carry_requests"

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
    "database_identity", "grant_sha256", "grant_history_sha256",
}
TARGET_KEYS = {"database_schema", "native_schema", "database_identity"}
REFERENCE_KEYS = {
    "settled_usd", "open_reservations_usd", "committed_usd", "unknown_dispatched_count",
    "excluded_subscription_requests", "coverage", "ceiling_usd", "since", "budget_digest",
}
TOTALS_KEYS = {"requests", "usage", "settled_usd", "reserved_usd"}
MEMBERSHIP_COLUMNS = ("request_id", "request_key", "manifest_sha256", "request_json")
CARRY_KEYS = {
    "present", "source_receipt", "source_membership", "absence", "request_ids",
    "count", "requests_sha256",
}
# The previous installation receipt is embedded unchanged, so the carried subset
# is bound to its exact export rather than to the current live ledger.
SOURCE_RECEIPT_KEYS = {
    "manifest_sha256", "state_sha256", "source_revision", "source_image",
    "source_database_schema", "source_native_schema", "target_database_schema",
    "target_native_schema", "requests_count", "usage_count", "requests_sha256",
    "usage_sha256", "settled_usd", "reserved_usd", "reference_json", "imported_at",
    "receipt_sha256",
}
ABSENCE_KEYS = {
    "source_record", "source_state_sha256", "source_database_schema",
    "source_native_schema", "source_database_identity",
}
ABSENCE_RECORD = "no_receipt_and_no_membership"
DATABASE_IDENTITY_PATTERN = r"[0-9a-f]{64}"
SHA256_PATTERN = r"[0-9a-f]{64}"


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical(value) if not isinstance(value, bytes) else value).hexdigest()


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        raise InstallationError(f"The financial manifest {label} is invalid.")
    if value in {"pg_catalog", "information_schema"} or value.startswith("pg_"):
        raise InstallationError(f"The financial manifest {label} is invalid.")
    return value


def _schema(value: Any, label: str) -> str:
    return _identifier(value, label)


def _qualify(schema: str, relation: str) -> str:
    return f'"{schema}"."{relation}"'


@dataclass(frozen=True)
class TargetSchemas:
    product_schema: str
    native_schema: str


@dataclass(frozen=True)
class PinnedTarget:
    product_schema: str
    native_schema: str
    database_identity: str


@dataclass(frozen=True)
class CarryPin:
    """The protected installation expectation for the canonical DB receipt checker."""

    manifest_sha256: str
    receipt_sha256: str
    carried_count: int
    carried_sha256: str
    ids: frozenset[str]


def target_schemas(state: Mapping[str, Any], values: Mapping[str, str]) -> TargetSchemas:
    """Bind the manifest target schemas to the persisted installation and its configuration."""
    product_schema = _schema(state.get("product_schema"), "target product schema")
    native_schema = _schema(state.get("native_schema"), "target native schema")
    configured = fresh_schema_names(values)
    if configured != (product_schema, native_schema):
        raise InstallationError(
            "The initialized installation schema pair differs from its validated configuration; "
            "use an explicit migration.",
        )
    return TargetSchemas(product_schema=product_schema, native_schema=native_schema)


async def actual_database_identity(connection) -> str:
    """Return the canonical identity of the physical database this connection uses.

    A DSN aliases the same database; only ``system_identifier`` plus the current
    ``pg_database.oid`` proves which physical database is actually addressed.
    """
    row = (await connection.execute(text(
        "SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system()), "
        "(SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())"
    ))).one()
    system_identifier, database_oid = row
    if system_identifier is None or database_oid is None:
        raise InstallationError("The database actual identity is unavailable; financial carry is blocked.")
    return sha256({
        "system_identifier": str(system_identifier),
        "database_oid": int(database_oid),
    })


def carry_pin_from_state(state: Mapping[str, Any]) -> CarryPin | None:
    carry = state.get("financial_carry_receipt")
    if carry is None:
        # A running installation can get a grant through a later approval
        # without importing any historical requests.
        return None
    if state.get("operating_inference_grant") is None:
        raise InstallationError("A financial carry receipt exists without the protected operating grant.")
    try:
        if not isinstance(carry, dict) or carry.get("version") != 2:
            raise ValueError
        carried = carry["carried"]
        return CarryPin(
            manifest_sha256=carry["manifest_sha256"],
            receipt_sha256=carry["db_receipt_sha256"],
            carried_count=carried["count"],
            carried_sha256=carried["sha256"],
            ids=frozenset(carried["ids"]),
        )
    except (KeyError, TypeError, ValueError):
        raise InstallationError("The protected financial carry receipt is incomplete.") from None


def protected_financial_state(settings) -> dict[str, Any]:
    from .catalog_provisioning import protected_root

    state = read_state({"DATA_DIR": str(protected_root(settings))})
    if state is None:
        raise InstallationError("The protected installation state is missing; recovery is blocked.")
    return state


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


def _empty_request_hash() -> str:
    return _row_hash(REQUEST_COLUMNS, [])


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
    target: PinnedTarget
    carried: dict[str, Any]
    carried_rows: list[dict[str, Any]]
    carried_ids: frozenset[str]


def load_manifest(path: str, expected_sha256: str, *, target: TargetSchemas) -> tuple[Manifest, str]:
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
    return validate_document(document, digest, target=target), digest


def _validate_carried(
    document: dict[str, Any], requests: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], frozenset[str]]:
    source = document["source"]
    carried = document["carried"]
    if not isinstance(carried, dict) or set(carried) != CARRY_KEYS:
        raise InstallationError("The financial manifest carried subset is invalid.")
    present = carried["present"]
    if type(present) is not bool:
        raise InstallationError("The financial manifest carried subset is invalid.")
    request_ids = carried["request_ids"]
    if (not isinstance(request_ids, list) or any(not isinstance(item, str) or not item for item in request_ids)
            or len(set(request_ids)) != len(request_ids)
            or request_ids != sorted(request_ids)):
        raise InstallationError("The financial manifest carried request set is invalid.")
    if type(carried["count"]) is not int or carried["count"] < 0:
        raise InstallationError("The financial manifest carried count is invalid.")
    if not isinstance(carried["requests_sha256"], str) or not re.fullmatch(
        SHA256_PATTERN, carried["requests_sha256"],
    ):
        raise InstallationError("The financial manifest carried hash is invalid.")

    if not present:
        if carried["source_receipt"] is not None or carried["source_membership"] is not None:
            raise InstallationError("An absent carried subset cannot name a source receipt or membership.")
        absence = carried["absence"]
        if not isinstance(absence, dict) or set(absence) != ABSENCE_KEYS:
            raise InstallationError("The financial manifest absence evidence is invalid.")
        if absence["source_record"] != ABSENCE_RECORD:
            raise InstallationError("The financial manifest absence evidence is invalid.")
        if not isinstance(absence["source_state_sha256"], str) or not re.fullmatch(
            SHA256_PATTERN, absence["source_state_sha256"],
        ):
            raise InstallationError("The financial manifest absence evidence is invalid.")
        if (absence["source_database_schema"], absence["source_native_schema"],
                absence["source_database_identity"]) != (
            source["database_schema"], source["native_schema"], source["database_identity"],
        ):
            raise InstallationError("The financial manifest absence evidence does not bind the source.")
        if (request_ids or carried["count"] != 0
                or carried["requests_sha256"] != _empty_request_hash()):
            raise InstallationError("An absent carried subset must be explicitly empty.")
        return carried, [], frozenset()

    if carried["absence"] is not None:
        raise InstallationError("A present carried subset cannot carry absence evidence.")
    receipt = carried["source_receipt"]
    membership = carried["source_membership"]
    if not isinstance(receipt, dict) or set(receipt) != SOURCE_RECEIPT_KEYS:
        raise InstallationError("The original source carry receipt is invalid.")
    if not isinstance(receipt["receipt_sha256"], str) or receipt["receipt_sha256"] != sha256(
        {key: value for key, value in receipt.items() if key != "receipt_sha256"},
    ):
        raise InstallationError("The original source carry receipt self-hash is invalid.")
    # The receipt's source is the earlier export, not the current installation
    # that received it and may have upgraded since that carry.
    origin_revision, origin_image = receipt["source_revision"], receipt["source_image"]
    if (not isinstance(origin_revision, str) or not re.fullmatch(r"[0-9a-f]{40}", origin_revision)
            or not isinstance(origin_image, str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", origin_image)):
        raise InstallationError("The original carry receipt has an invalid origin image or revision.")
    if (receipt["target_database_schema"], receipt["target_native_schema"]) != (
            source["database_schema"], source["native_schema"]):
        raise InstallationError("The original carry receipt did not target the current source schemas.")
    if not isinstance(receipt["manifest_sha256"], str) or not re.fullmatch(
        SHA256_PATTERN, receipt["manifest_sha256"],
    ):
        raise InstallationError("The original source manifest digest is invalid.")
    if not isinstance(membership, dict) or set(membership) != {"columns", "rows"}:
        raise InstallationError("The original source membership is invalid.")
    _check_columns(membership["columns"], MEMBERSHIP_COLUMNS, "source membership")
    if not isinstance(membership["rows"], list):
        raise InstallationError("The original source membership rows are invalid.")

    by_id = {row["id"]: row for row in requests}
    membership_ids: set[str] = set()
    membership_keys: set[str] = set()
    carried_rows: list[list[Any]] = []
    for raw_row in membership["rows"]:
        if not isinstance(raw_row, list) or len(raw_row) != len(MEMBERSHIP_COLUMNS):
            raise InstallationError("The original source membership row shape is invalid.")
        request_id, request_key, manifest_sha, request_json = raw_row
        if (not isinstance(request_id, str) or not request_id
                or not isinstance(request_key, str) or not request_key
                or not isinstance(request_json, str)
                or request_id in membership_ids or request_key in membership_keys
                or manifest_sha != receipt["manifest_sha256"]):
            raise InstallationError("The original source membership row identity is invalid.")
        try:
            row = json.loads(request_json)
        except (ValueError, TypeError):
            raise InstallationError("The original source membership request bytes are invalid.") from None
        if not isinstance(row, list) or len(row) != len(REQUEST_COLUMNS) or canonical(row).decode() != request_json:
            raise InstallationError("The original source membership request bytes are invalid.")
        if row[0] != request_id or row[1] != request_key:
            raise InstallationError("The original source membership request bytes are invalid.")
        ledger = by_id.get(request_id)
        if ledger is None or canonical([ledger[name] for name in REQUEST_COLUMNS]).decode() != request_json:
            raise InstallationError("A carried request is missing from or differs in the imported ledger.")
        membership_ids.add(request_id)
        membership_keys.add(request_key)
        carried_rows.append(row)
    if (receipt["requests_count"] != len(carried_rows)
            or carried["count"] != len(carried_rows)
            or receipt["requests_sha256"] != _row_hash(REQUEST_COLUMNS, carried_rows)
            or carried["requests_sha256"] != receipt["requests_sha256"]
            or set(request_ids) != membership_ids):
        raise InstallationError("The financial manifest carried subset differs from its source membership.")
    return carried, _row_dicts(REQUEST_COLUMNS, carried_rows, "carried"), frozenset(membership_ids)


def validate_document(
    document: dict[str, Any], raw_sha256: str, *, target: TargetSchemas,
) -> Manifest:
    if not isinstance(document, dict) or set(document) != {
        "version", "source", "target", "grant", "grant_history", "reference", "tables", "totals", "carried",
    } or document.get("version") != 2:
        raise InstallationError("The financial manifest v2 shape is invalid.")

    source = document["source"]
    pinned_target = document["target"]
    if not isinstance(source, dict) or set(source) != SOURCE_KEYS:
        raise InstallationError("The financial manifest source identity is invalid.")
    if not isinstance(pinned_target, dict) or set(pinned_target) != TARGET_KEYS:
        raise InstallationError("The financial manifest target identity is invalid.")
    source_schema = _schema(source["database_schema"], "source database schema")
    source_native = _schema(source["native_schema"], "source native schema")
    if source_schema == source_native:
        raise InstallationError("The financial manifest source schemas must be distinct.")
    if not re.fullmatch(DATABASE_IDENTITY_PATTERN, source.get("database_identity", "")):
        raise InstallationError("The financial manifest source database identity is invalid.")
    target_schema = _schema(pinned_target["database_schema"], "target database schema")
    target_native = _schema(pinned_target["native_schema"], "target native schema")
    if target_schema == target_native:
        raise InstallationError("The financial manifest target schemas must be distinct.")
    if not re.fullmatch(DATABASE_IDENTITY_PATTERN, pinned_target.get("database_identity", "")):
        raise InstallationError("The financial manifest target database identity is invalid.")
    if (target_schema, target_native) != (target.product_schema, target.native_schema):
        raise InstallationError("The financial manifest target differs from the protected installation target.")
    if source["database_identity"] == pinned_target["database_identity"]:
        raise InstallationError(
            "The financial manifest source and target must be distinct actual databases, "
            "even when their schema names or DSNs differ.",
        )
    if not re.fullmatch(r"[0-9a-f]{40}", source.get("revision", "")) or not re.fullmatch(
        r"[^\s@]+@sha256:[0-9a-f]{64}", source.get("image", ""),
    ):
        raise InstallationError("The financial manifest source image/revision is invalid.")
    try:
        datetime.fromisoformat(source["exported_at"])
    except (ValueError, TypeError):
        raise InstallationError("The financial manifest export time is invalid.") from None
    if not re.fullmatch(SHA256_PATTERN, source.get("grant_sha256", "")) or not re.fullmatch(
        SHA256_PATTERN, source.get("grant_history_sha256", ""),
    ):
        raise InstallationError("The financial manifest grant pins are invalid.")
    try:
        grant = OperatingInferenceGrant.model_validate(document["grant"])
        history = read_grant_history(document["grant_history"])
        validate_grant_chain([*history, grant])
    except (ValueError, TypeError):
        raise InstallationError("The financial manifest grant chain is invalid.") from None
    _verify_grant_pins(grant, history, source)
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
    carried, carried_rows, carried_ids = _validate_carried(document, requests)
    return Manifest(
        document=document, raw_sha256=raw_sha256, grant=grant, history=history,
        requests=requests, usage=usage, reference=reference, totals=totals,
        target=PinnedTarget(target_schema, target_native, pinned_target["database_identity"]),
        carried=carried, carried_rows=carried_rows, carried_ids=carried_ids,
    )


def _verify_grant_pins(
    grant: OperatingInferenceGrant, history: list[OperatingInferenceGrant], source: Mapping[str, Any],
) -> None:
    if grant.canonical_sha256 != source.get("grant_sha256"):
        raise InstallationError("The financial carry grant hash does not match its exported pin.")
    if sha256([grant_history_entry(item) for item in history]) != source.get("grant_history_sha256"):
        raise InstallationError("The financial carry grant history hash does not match its exported pin.")


def expected_reference(
    grant: OperatingInferenceGrant, requests: list[dict[str, Any]], usage: list[dict[str, Any]],
) -> dict[str, Any]:
    indexed = {}
    for row in usage:
        indexed.setdefault(
            (row["id"], row["request_key"], row["session_id"], row["turn_id"],
             row["actor_id"], row["model"], row["provider_scope"]),
            row,
        )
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
            except (TypeError, ValueError, OverflowError):
                unknown += 1
                continue
        # read_standing_budget joins usage.id = request.request_key and
        # usage.request_key = request.request_key, never the request UUID.
        joined = indexed.get(
            (row["request_key"], row["request_key"], row["session_id"], row["turn_id"],
             row["actor_id"], row["model"], row["gateway_scope"]),
        )
        if excluded_ledger_attempt(row, joined):
            excluded += 1
            continue
        actual = ledger_settled_cost(row, joined)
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
    receipt = manifest.carried.get("source_receipt") if manifest.carried["present"] else None
    return {
        "manifest_sha256": manifest.raw_sha256,
        "state_sha256": state_sha256,
        "source_revision": source["revision"],
        "source_image": source["image"],
        "source_database_schema": source["database_schema"],
        "source_native_schema": source["native_schema"],
        "source_database_identity": source["database_identity"],
        "target_database_schema": manifest.target.product_schema,
        "target_native_schema": manifest.target.native_schema,
        "target_database_identity": manifest.target.database_identity,
        "requests_count": len(manifest.requests),
        "usage_count": len(manifest.usage),
        "requests_sha256": _row_hash(REQUEST_COLUMNS, [
            [row[name] for name in REQUEST_COLUMNS] for row in manifest.requests
        ]),
        "usage_sha256": _row_hash(USAGE_COLUMNS, [
            [row[name] for name in USAGE_COLUMNS] for row in manifest.usage
        ]),
        "carried_count": manifest.carried["count"],
        "carried_sha256": manifest.carried["requests_sha256"],
        "carried_source_receipt_sha256": receipt["receipt_sha256"] if receipt else None,
        "carried_source_manifest_sha256": receipt["manifest_sha256"] if receipt else None,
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
    if (state.get("product_schema"), state.get("native_schema")) != (
            manifest.target.product_schema, manifest.target.native_schema):
        raise InstallationError("Financial carry requires the protected installation's schema pair.")
    if state.get("upgrade"):
        raise InstallationError("Complete the pending maintenance upgrade before financial carry.")
    if state.get("activation_command") or state.get("activation_intent"):
        raise InstallationError("Recover the pending activation before changing financial state.")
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
    from .product_schema import PRODUCT_SCHEMA_VERSION

    version = await connection.scalar(text(
        f'SELECT version FROM {_qualify(native_schema, "taskonaut_schema_versions")}'
    ))
    if version != PRODUCT_SCHEMA_VERSION:
        raise InstallationError("The native schema is not the current fresh baseline.")


async def _tables_empty(connection, native_schema: str) -> None:
    for table in (REQUESTS, USAGE):
        populated = await connection.scalar(text(
            f'SELECT EXISTS (SELECT 1 FROM {_qualify(native_schema, table)})'
        ))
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
        f'SELECT {selected} FROM {_qualify(schema, table)} ORDER BY "{columns[0]}"'
    ))
    return [list(row) for row in result]


async def _membership_columns(connection, native_schema: str) -> None:
    error = "Financial carry request membership is missing or invalid; recovery is blocked."
    table_name = _qualify(native_schema, CARRY_REQUESTS)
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
    ), {"name": table_name, "receipt": _qualify(native_schema, RECEIPT)})).all()
    definitions = {(kind, definition, references) for kind, definition, references in constraints}
    if (not any(kind == "p" and definition == "PRIMARY KEY (request_id)" for kind, definition, _ in definitions)
            or not any(kind == "u" and definition == "UNIQUE (request_key)" for kind, definition, _ in definitions)
            or not any(kind == "f" and references and definition.startswith("FOREIGN KEY (manifest_sha256) ")
                       and definition.endswith("(manifest_sha256)") for kind, definition, references in definitions)):
        raise InstallationError(error)


async def _carried_request_ids(
    connection, native_schema: str, *,
    manifest: Manifest | None = None,
    pin: CarryPin | None = None,
) -> frozenset[str]:
    """Canonical DB receipt checker for the source-validated historical subset.

    ``pin`` is the protected installation expectation. When it is absent the
    installation has no financial carry and both carry tables must also be
    absent; a leftover receipt then refuses instead of making historical rows
    look native. ``manifest`` is used by the one-time installer and repair path.
    """
    error = "Financial carry request membership is missing or invalid; recovery is blocked."
    if manifest is not None and pin is not None:
        raise InstallationError(error)
    try:
        exists = await connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"),
                                         {"name": _qualify(native_schema, RECEIPT)})
        membership_exists = await connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"),
                                                    {"name": _qualify(native_schema, CARRY_REQUESTS)})
        if not exists and not membership_exists:
            if pin is not None:
                raise InstallationError(
                    "The protected financial carry exists but its database receipt or membership is missing; "
                    "recovery is blocked.",
                )
            return frozenset()
        if not exists or not membership_exists:
            raise InstallationError(error)
        if pin is None and manifest is None:
            raise InstallationError(
                "A database financial carry exists without the protected installation state; "
                "retry the original import.",
            )
        await _membership_columns(connection, native_schema)
        receipts = (await connection.execute(text(
            f'SELECT * FROM {_qualify(native_schema, RECEIPT)}'
        ))).mappings().all()
        if len(receipts) != 1:
            raise InstallationError(error)
        receipt = dict(receipts[0])
        if receipt.get("receipt_sha256") != sha256({k: v for k, v in receipt.items() if k != "receipt_sha256"}):
            raise InstallationError(error)
        if (type(receipt.get("carried_count")) is not int
                or not isinstance(receipt.get("carried_sha256"), str)
                or not isinstance(receipt.get("manifest_sha256"), str)
                or not isinstance(receipt.get("receipt_sha256"), str)):
            raise InstallationError(error)
        if pin is not None and (
            receipt["manifest_sha256"] != pin.manifest_sha256
            or receipt["receipt_sha256"] != pin.receipt_sha256
            or receipt["carried_count"] != pin.carried_count
            or receipt["carried_sha256"] != pin.carried_sha256
        ):
            raise InstallationError(
                "The database financial carry receipt differs from the protected installation state.",
            )
        entries = (await connection.execute(text(
            f'SELECT {", ".join(MEMBERSHIP_COLUMNS)} FROM {_qualify(native_schema, CARRY_REQUESTS)}'
        ))).all()
        rows: list[list[Any]] = []
        ids: set[str] = set()
        keys: set[str] = set()
        for request_id, request_key, digest, request_json in entries:
            try:
                row = json.loads(request_json)
            except (TypeError, ValueError):
                raise InstallationError(error) from None
            if (not isinstance(row, list) or len(row) != len(REQUEST_COLUMNS)
                    or not isinstance(request_id, str) or not request_id
                    or not isinstance(request_key, str) or not request_key
                    or not isinstance(request_json, str) or canonical(row).decode() != request_json
                    or row[0] != request_id or row[1] != request_key
                    or request_id in ids or request_key in keys or digest != receipt["manifest_sha256"]):
                raise InstallationError(error)
            ids.add(request_id)
            keys.add(request_key)
            rows.append(row)
        if len(rows) != receipt["carried_count"] or _row_hash(REQUEST_COLUMNS, rows) != receipt["carried_sha256"]:
            raise InstallationError(error)
        if pin is not None and frozenset(ids) != pin.ids:
            raise InstallationError(
                "The database financial carry membership differs from the protected installation state.",
            )
        if manifest is not None:
            expected = [[row[name] for name in REQUEST_COLUMNS] for row in manifest.carried_rows]
            if (receipt["manifest_sha256"] != manifest.raw_sha256
                    or ids != set(manifest.carried_ids)
                    or sorted(rows, key=lambda row: row[0]) != sorted(expected, key=lambda row: row[0])):
                raise InstallationError(error)
        return frozenset(ids)
    except InstallationError:
        raise
    except (SQLAlchemyError, KeyError, TypeError, ValueError):
        raise InstallationError(error) from None


async def carried_request_ids(connection, *, pin: CarryPin | None) -> frozenset[str]:
    """Return the protected historical IDs in the connection's native schema."""
    schema = await connection.scalar(text("SELECT current_schema()"))
    if not isinstance(schema, str):
        raise InstallationError("Financial carry request membership is missing or invalid; recovery is blocked.")
    # PostgreSQL identifiers can contain quotes; escape the server-provided name.
    return await _carried_request_ids(connection, schema.replace('"', '""'), pin=pin)


async def bind_carried_request_membership(connection, manifest: Manifest, native_schema: str) -> None:
    """Bind only the verified source-validated subset to its existing receipt."""
    schema = _schema(native_schema, "target native schema")
    try:
        exists = await connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"),
                                         {"name": _qualify(schema, CARRY_REQUESTS)})
        if exists:
            await _carried_request_ids(connection, schema, manifest=manifest)
            return
        row = (await connection.execute(text(
            f'SELECT * FROM {_qualify(schema, RECEIPT)} WHERE manifest_sha256=:manifest'
        ), {"manifest": manifest.raw_sha256})).mappings().one_or_none()
        expected_rows = [[request[name] for name in REQUEST_COLUMNS] for request in manifest.requests]
        actual_rows = await _db_rows(connection, schema, REQUESTS, REQUEST_COLUMNS)
        if (row is None or dict(row) != {
                **_receipt_fields(manifest, row["state_sha256"], row["imported_at"]),
                "receipt_sha256": sha256({
                    key: value for key, value in dict(row).items() if key != "receipt_sha256"
                }),
            }
                or row["requests_count"] != len(expected_rows)
                or row["requests_sha256"] != _row_hash(REQUEST_COLUMNS, expected_rows)
                or _row_hash(REQUEST_COLUMNS, actual_rows) != row["requests_sha256"]
                or len(actual_rows) != len(expected_rows)):
            raise InstallationError("Financial carry request membership is missing or invalid; recovery is blocked.")
        await connection.execute(text(
            f'CREATE TABLE {_qualify(schema, CARRY_REQUESTS)} ('
            'request_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, '
            f'manifest_sha256 TEXT NOT NULL REFERENCES {_qualify(schema, RECEIPT)} (manifest_sha256), '
            'request_json TEXT NOT NULL)'
        ))
        if manifest.carried_rows:
            await connection.execute(text(
                f'INSERT INTO {_qualify(schema, CARRY_REQUESTS)} '
                '(request_id, request_key, manifest_sha256, request_json) '
                'VALUES (:request_id, :request_key, :manifest_sha256, :request_json)'
            ), [{"request_id": request["id"], "request_key": request["request_key"],
                 "manifest_sha256": manifest.raw_sha256,
                 "request_json": canonical([request[name] for name in REQUEST_COLUMNS]).decode()}
                for request in manifest.carried_rows])
        await _carried_request_ids(connection, schema, manifest=manifest)
    except InstallationError:
        raise
    except (SQLAlchemyError, KeyError, TypeError, ValueError):
        raise InstallationError(
            "Financial carry request membership is missing or invalid; recovery is blocked."
        ) from None


async def _verify_db_receipt(
    connection, manifest: Manifest, state_sha256: str, native_schema: str,
) -> None:
    row = (await connection.execute(text(
        f'SELECT * FROM {_qualify(native_schema, RECEIPT)} WHERE manifest_sha256=:manifest'
    ), {"manifest": manifest.raw_sha256})).mappings().one_or_none()
    if row is None:
        raise InstallationError("The committed financial carry receipt is missing.")
    current = dict(row)
    fields = _receipt_fields(manifest, state_sha256, current["imported_at"])
    if current != {**fields, "receipt_sha256": sha256(fields)}:
        raise InstallationError("The committed financial carry receipt differs from this manifest/state.")
    await _carried_request_ids(connection, native_schema, manifest=manifest)
    rows = await _db_rows(connection, native_schema, REQUESTS, REQUEST_COLUMNS)
    if _row_hash(REQUEST_COLUMNS, rows) != row["requests_sha256"] or len(rows) != row["requests_count"]:
        raise InstallationError("The imported request rows do not match their receipt.")
    usage = await _db_rows(connection, native_schema, USAGE, USAGE_COLUMNS)
    if _row_hash(USAGE_COLUMNS, usage) != row["usage_sha256"] or len(usage) != row["usage_count"]:
        raise InstallationError("The imported usage rows do not match their receipt.")


async def install_financial_state(
    engine: AsyncEngine, environment: Mapping[str, str], *, manifest: Manifest,
    state_sha256: str, target: TargetSchemas,
) -> dict[str, Any]:
    if (manifest.target.product_schema, manifest.target.native_schema) != (
            target.product_schema, target.native_schema):
        raise InstallationError("The financial manifest target differs from the protected installation target.")
    state = read_state(environment)
    _preflight(state, environment, manifest, state_sha256)
    assert state is not None
    native_schema = _schema(state["native_schema"], "target native schema")
    product_schema = _schema(state["product_schema"], "target product schema")
    if (product_schema, native_schema) != (target.product_schema, target.native_schema):
        raise InstallationError("The protected installation schema pair changed after manifest validation.")
    async with engine.begin() as connection:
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
        receipt_table = await connection.scalar(text(
            "SELECT to_regclass(:name) IS NOT NULL"
        ), {"name": _qualify(native_schema, RECEIPT)})
        existing = None
        if receipt_table:
            existing = await connection.scalar(text(
                f'SELECT manifest_sha256 FROM {_qualify(native_schema, RECEIPT)} WHERE manifest_sha256=:manifest'
            ), {"manifest": manifest.raw_sha256})
        protected = state.get("financial_carry_receipt")
        if protected is not None:
            if existing is None:
                raise InstallationError(
                    "The protected financial carry receipt exists but the database receipt is missing or foreign; "
                    "restore the exact database receipt instead of importing again.",
                )
            if (state.get("operating_inference_grant") != manifest.grant.model_dump(mode="json")
                    or state.get("operating_inference_grant_history") != [
                        grant_history_entry(item) for item in manifest.history
                    ]):
                raise InstallationError("The operating grant or history differs from the protected manifest.")
        if existing is not None:
            await _verify_db_receipt(connection, manifest, state_sha256, native_schema)
        else:
            if receipt_table:
                raise InstallationError("A different financial carry receipt already exists.")
            await _tables_empty(connection, native_schema)
            await connection.execute(text(
                f'CREATE TABLE {_qualify(native_schema, RECEIPT)} ('
                "manifest_sha256 TEXT PRIMARY KEY, state_sha256 TEXT NOT NULL, source_revision TEXT NOT NULL, "
                "source_image TEXT NOT NULL, source_database_schema TEXT NOT NULL, source_native_schema TEXT NOT NULL, "
                "source_database_identity TEXT NOT NULL, "
                "target_database_schema TEXT NOT NULL, target_native_schema TEXT NOT NULL, "
                "target_database_identity TEXT NOT NULL, "
                "requests_count INTEGER NOT NULL, usage_count INTEGER NOT NULL, "
                "requests_sha256 TEXT NOT NULL, usage_sha256 TEXT NOT NULL, "
                "carried_count INTEGER NOT NULL, carried_sha256 TEXT NOT NULL, "
                "carried_source_receipt_sha256 TEXT, carried_source_manifest_sha256 TEXT, "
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
                    f'INSERT INTO {_qualify(native_schema, table)} ({names}) VALUES ({placeholders})'
                ), [{f"v{index}": row[name] for index, name in enumerate(columns)} for row in rows])
            imported_at = now()
            fields = _receipt_fields(manifest, state_sha256, imported_at)
            receipt_sha = sha256(fields)
            await connection.execute(text(
                f'INSERT INTO {_qualify(native_schema, RECEIPT)} VALUES ('
                ":manifest_sha256, :state_sha256, :source_revision, :source_image, :source_database_schema, "
                ":source_native_schema, :source_database_identity, :target_database_schema, :target_native_schema, "
                ":target_database_identity, :requests_count, :usage_count, :requests_sha256, :usage_sha256, "
                ":carried_count, :carried_sha256, :carried_source_receipt_sha256, "
                ":carried_source_manifest_sha256, :settled_usd, :reserved_usd, "
                ":reference_json, :receipt_sha256, :imported_at)"
            ), {**fields, "receipt_sha256": receipt_sha})
            await bind_carried_request_membership(connection, manifest, native_schema)
        receipt = (await connection.execute(text(
            f'SELECT * FROM {_qualify(native_schema, RECEIPT)} WHERE manifest_sha256=:manifest'
        ), {"manifest": manifest.raw_sha256})).mappings().one()
        if protected is not None and receipt["receipt_sha256"] != protected.get("db_receipt_sha256"):
            raise InstallationError("The database financial carry receipt differs from the protected installation state.")
        if receipt["receipt_sha256"] != sha256({key: value for key, value in dict(receipt).items()
                                                if key != "receipt_sha256"}):
            raise InstallationError("The financial carry receipt hash is invalid.")
        await connection.execute(text(f'SET LOCAL search_path TO "{native_schema}", pg_catalog'))
        standing = await read_standing_budget(connection, manifest.grant.budget)
        compare_reference(standing, manifest.reference)
    receipt_source = manifest.carried.get("source_receipt") if manifest.carried["present"] else None
    carry = {
        "version": 2, "manifest_sha256": manifest.raw_sha256, "state_sha256": state_sha256,
        "db_receipt_sha256": receipt["receipt_sha256"],
        "source": dict(manifest.document["source"]), "target": dict(manifest.document["target"]),
        "requests": {"count": receipt["requests_count"], "sha256": receipt["requests_sha256"]},
        "usage": {"count": receipt["usage_count"], "sha256": receipt["usage_sha256"]},
        "carried": {
            "count": receipt["carried_count"], "sha256": receipt["carried_sha256"],
            "source_receipt_sha256": receipt["carried_source_receipt_sha256"],
            "source_manifest_sha256": receipt["carried_source_manifest_sha256"],
            "ids": sorted(manifest.carried_ids),
        },
        "totals": dict(manifest.totals), "reference": dict(manifest.reference),
        "imported_at": receipt["imported_at"],
    }
    if receipt_source is not None:
        carry["carried"]["source_receipt_sha256"] = receipt_source["receipt_sha256"]
    candidate = {
        **state,
        "operating_inference_grant": manifest.grant.model_dump(mode="json"),
        "operating_inference_grant_history": [grant_history_entry(item) for item in manifest.history],
        "financial_carry_receipt": carry,
    }
    write_state(environment, candidate)
    return {"financial_carry": "already_carried" if state.get("financial_carry_receipt") else "installed",
            "manifest_sha256": manifest.raw_sha256, "db_receipt_sha256": receipt["receipt_sha256"],
            "carried_count": receipt["carried_count"], "carried_sha256": receipt["carried_sha256"]}


async def verify_activation_carry(
    engine: AsyncEngine, state: dict, budget: InferenceBudget | None, target: TargetSchemas,
) -> None:
    carry = state.get("financial_carry_receipt")
    grant = state.get("operating_inference_grant")
    if grant is None:
        if carry is not None:
            raise InstallationError("A financial carry receipt exists without the protected operating grant.")
        async with engine.connect() as connection:
            await _carried_request_ids(connection, target.native_schema)
            await _tables_empty(connection, target.native_schema)
        return
    if not isinstance(carry, dict) or not isinstance(grant, dict):
        raise InstallationError("An operating grant exists without its financial carry receipt.")
    try:
        current = OperatingInferenceGrant.model_validate(grant)
        history = read_grant_history(state.get("operating_inference_grant_history"))
        validate_grant_chain([*history, current])
    except (ValueError, TypeError):
        raise InstallationError("The protected operating grant chain is invalid.") from None
    if (carry.get("version") != 2 or carry.get("manifest_sha256") is None
            or carry.get("db_receipt_sha256") is None or not isinstance(carry.get("carried"), dict)):
        raise InstallationError("The protected financial carry receipt is incomplete.")
    if not isinstance(source := carry.get("source"), dict):
        raise InstallationError("The protected financial carry source is incomplete.")
    chain = [*history, current]
    matches = [index for index, item in enumerate(chain)
               if item.canonical_sha256 == source.get("grant_sha256")]
    if len(matches) != 1:
        raise InstallationError("The financial carry grant hash is not uniquely present in the protected chain.")
    anchor_index = matches[0]
    anchor = chain[anchor_index]
    _verify_grant_pins(anchor, chain[:anchor_index], source)
    if (state.get("product_schema"), state.get("native_schema")) != (
            target.product_schema, target.native_schema):
        raise InstallationError("The protected financial carry target differs from the installation.")
    if not isinstance(carry.get("target"), dict) or set(carry["target"]) != TARGET_KEYS:
        raise InstallationError("The protected financial carry target is incomplete.")
    if (carry["target"]["database_schema"], carry["target"]["native_schema"]) != (
            target.product_schema, target.native_schema):
        raise InstallationError("The protected financial carry target differs from the installation.")
    if budget is None or budget != current.budget or budget.digest != current.budget_digest:
        raise InstallationError("Activation requires the protected grant's exact budget.")
    async with engine.connect() as connection:
        await _verify_db_receipt_from_state(connection, carry, target.native_schema)
        await connection.execute(text(f'SET LOCAL search_path TO "{target.native_schema}", pg_catalog'))
        standing = await read_standing_budget(connection, anchor.budget)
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


async def _verify_db_receipt_from_state(connection, carry: dict[str, Any], native_schema: str) -> None:
    schema = _schema(native_schema, "target native schema")
    target = carry.get("target")
    source = carry.get("source")
    if not isinstance(target, dict) or not isinstance(source, dict):
        raise InstallationError("The protected financial carry receipt is incomplete.")
    actual = await actual_database_identity(connection)
    if actual != target.get("database_identity"):
        raise InstallationError(
            "The target database actual identity differs from the protected financial carry target.",
        )
    if actual == source.get("database_identity"):
        raise InstallationError(
            "The protected financial carry source and target are the same actual database.",
        )
    row = (await connection.execute(text(
        f'SELECT * FROM {_qualify(schema, RECEIPT)} WHERE manifest_sha256=:manifest'
    ), {"manifest": carry["manifest_sha256"]})).mappings().one_or_none()
    if row is None or row["receipt_sha256"] != carry.get("db_receipt_sha256"):
        raise InstallationError("The committed financial carry receipt is missing or changed.")
    payload = {key: value for key, value in dict(row).items() if key != "receipt_sha256"}
    if row["receipt_sha256"] != sha256(payload):
        raise InstallationError("The committed financial carry receipt hash is invalid.")
    if (row["target_database_schema"], row["target_native_schema"], row["target_database_identity"]) != (
            carry["target"]["database_schema"], carry["target"]["native_schema"],
            carry["target"]["database_identity"]):
        raise InstallationError("The committed financial carry target changed.")
    carried = carry.get("carried")
    if not isinstance(carried, dict):
        raise InstallationError("The protected financial carry receipt is incomplete.")
    pin = CarryPin(
        manifest_sha256=carry["manifest_sha256"],
        receipt_sha256=carry["db_receipt_sha256"],
        carried_count=carried["count"],
        carried_sha256=carried["sha256"],
        ids=frozenset(carried["ids"]),
    )
    carried_ids = await _carried_request_ids(connection, schema, pin=pin)
    if set(carried.get("ids", [])) != carried_ids:
        raise InstallationError("The carried request identifiers changed.")
    if (row["requests_count"] != carry["requests"]["count"] or row["usage_count"] != carry["usage"]["count"]
            or row["requests_sha256"] != carry["requests"]["sha256"]
            or row["usage_sha256"] != carry["usage"]["sha256"]):
        raise InstallationError("The imported row counts or hashes changed.")
    if (row["carried_count"] != carry["carried"]["count"]
            or row["carried_sha256"] != carry["carried"]["sha256"]
            or row["carried_source_receipt_sha256"] != carry["carried"]["source_receipt_sha256"]
            or row["carried_source_manifest_sha256"] != carry["carried"]["source_manifest_sha256"]):
        raise InstallationError("The carried subset changed.")
    requests = await _db_rows(connection, schema, REQUESTS, REQUEST_COLUMNS)
    usage = await _db_rows(connection, schema, USAGE, USAGE_COLUMNS)
    if _row_hash(REQUEST_COLUMNS, requests) != carry["requests"]["sha256"] or _row_hash(
        USAGE_COLUMNS, usage,
    ) != carry["usage"]["sha256"]:
        raise InstallationError("The imported financial rows no longer match the carry receipt.")
