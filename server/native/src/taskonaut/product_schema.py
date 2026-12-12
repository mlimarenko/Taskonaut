"""One fresh native application baseline; never invoked implicitly by startup.

Explicit release command integration:
    await provision_product_schema(engine, schema=config.native_schema,
                                   source_schema=config.product_schema)
Normal API/worker startup:
    await verify_product_schema(engine, schema=settings.database_schema)

The baseline is the current ORM inventory under one receipt identity. A new
schema is created with ``Base.metadata.create_all`` plus the reviewed immutable
triggers, the single receipt, and the untouched maintenance control row in the
same transaction. Only an explicit offline upgrade can replace a verified v2
receipt. The SDK owns its schema independently.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from importlib import import_module
from typing import Any, cast

from sqlalchemy import (
    CheckConstraint,
    Index,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.schema import CreateIndex

from .models import Base

PRODUCT_SCHEMA_VERSION = "taskonaut-baseline-v3"
MCP_UPGRADE_SOURCE = "taskonaut-baseline-v2"
RECEIPTS = "taskonaut_schema_versions"
DRAIN_STATE_TABLE = "taskonaut_product_drain_state"
DRAIN_STATE_COLUMNS = (
    "generation", "paused", "request_key", "request_fingerprint", "owner_pid", "owner_started", "source_policy",
)
GRANT_TABLE = "taskonaut_product_turn_authority"
GRANT_TRIGGER = "taskonaut_product_grant_immutable"
AUTOMATION_CONTEXT_TABLE = "taskonaut_product_automation_execution_contexts"
AUTOMATION_CONTEXT_TRIGGER = "taskonaut_product_automation_context_immutable"
CAPTURE_TABLE = "taskonaut_product_continuation_captures"
CAPTURE_TRIGGER = "taskonaut_product_continuation_capture_immutable"
GRANT_FUNCTION_BODY = (
    "BEGIN IF NEW IS DISTINCT FROM OLD THEN "
    "RAISE EXCEPTION 'Admitted product authority is immutable' USING ERRCODE='23514'; "
    "END IF; RETURN NEW; END"
)
CAPTURE_FUNCTION_BODY = (
    "BEGIN RAISE EXCEPTION 'Captured product workspace evidence is immutable' USING ERRCODE='55000'; END"
)
IMMUTABLE_TABLES = (
    "taskonaut_acceptance_submissions",
    "taskonaut_acceptance_records",
    "taskonaut_agent_graph_revisions",
    "taskonaut_agent_graph_admissions",
    "taskonaut_agent_graph_installations",
    "taskonaut_agent_graph_authorities",
    "taskonaut_agent_graph_closures",
    "taskonaut_product_execution_delegations",
    "taskonaut_product_execution_delegation_revocations",
)
# Frozen inventory used only to refuse an unmigrated old product schema. It is
# not a migration chain: the fresh baseline never writes or reads these names.
LEGACY_RELATIONS = frozenset({
    "moyai_acceptance_dispatch", "moyai_acceptance_records", "moyai_acceptance_submissions", "moyai_agent_graph_admissions",
    "moyai_agent_graph_defaults", "moyai_agent_graph_drafts", "moyai_agent_graph_installations", "moyai_agent_graph_reservations",
    "moyai_agent_graph_revisions", "moyai_agent_graph_runs", "moyai_agent_graph_visits", "moyai_artifacts",
    "moyai_billing_records", "moyai_billing_storage", "moyai_computer_desktops", "moyai_computer_leases",
    "moyai_computer_operations", "moyai_connections", "moyai_delegated_sessions", "moyai_delegated_turns",
    "moyai_deliveries", "moyai_delivery_schedule", "moyai_effects", "moyai_events",
    "moyai_goal_receipts", "moyai_goal_turns", "moyai_goals", "moyai_inference_usage",
    "moyai_login_attempts", "moyai_message_sources", "moyai_messages", "moyai_pr_publications",
    "moyai_product_automation_bindings", "moyai_product_automation_chat_grants", "moyai_product_automation_event_cursors", "moyai_product_automation_execution_contexts",
    "moyai_product_automation_occurrences", "moyai_product_automation_operations", "moyai_product_automation_turns", "moyai_product_continuation_captures",
    "moyai_product_continuations", "moyai_product_credential_requests", "moyai_product_drain_receipts", "moyai_product_drain_state",
    "moyai_product_drain_workers", "moyai_product_execution_contexts", "moyai_product_git_operations", "moyai_product_inference_requests",
    "moyai_product_memory_barriers", "moyai_product_memory_operations", "moyai_product_memory_reviews", "moyai_product_slack_bindings",
    "moyai_product_turn_authority", "moyai_product_workspace_restorations", "moyai_session_folders", "moyai_session_links",
    "moyai_session_preferences", "moyai_session_reads", "moyai_sessions", "moyai_setting_automation_runs",
    "moyai_setting_automations", "moyai_setting_secrets", "moyai_setting_skills", "moyai_slack_activity",
    "moyai_slack_inbox", "moyai_slack_threads", "moyai_slack_turn_sources", "moyai_subagent_labels",
    "moyai_swarm_members", "moyai_swarm_missions", "moyai_swarm_operations", "moyai_swarm_posts",
    "moyai_swarm_turns", "moyai_turn_images", "moyai_turns", "moyai_uploads",
    "moyai_users",
})
MIGRATIONS = ((PRODUCT_SCHEMA_VERSION, LEGACY_RELATIONS),)
COLUMN_MIGRATIONS: dict[str, frozenset[tuple[str, str]]] = {}
IDENTITY_COLUMNS = {"actor_id", "owner_id", "author_id", "user_id", "last_actor_id", "scope_key"}


def current_column_migrations() -> dict[str, frozenset[tuple[str, str]]]:
    """The fresh baseline already contains every current column."""
    return {}


class ProductSchemaError(RuntimeError):
    pass


def reject_unmigrated_product_relations(connection, schema: str) -> None:
    """Refuse serving a schema that still contains the exact old product relations.

    A partially migrated old schema must fail closed instead of being adopted by
    the fresh ORM. The set is the frozen v27 relation inventory; a blind
    "any extra table" rule would also reject legitimate future relations.
    """
    if not isinstance(schema, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
        raise ProductSchemaError("Invalid product schema name.")
    if connection.dialect.name == "sqlite":
        if schema != "main":
            raise ProductSchemaError("SQLite schema verification requires the main database.")
        rows = connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'").all()
        names = {row[0] for row in rows}
    elif connection.dialect.name == "postgresql":
        rows = connection.execute(text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=:schema AND c.relkind IN ('r','p','v','m','f')"
        ), {"schema": schema}).all()
        names = {row[0] for row in rows}
    else:
        raise ProductSchemaError("Unsupported database for product schema verification.")
    if LEGACY_RELATIONS.intersection(names):
        raise ProductSchemaError(
            "Old product relations are present; the fresh baseline installer refuses to adopt a "
            "partially migrated schema. Install into an empty schema."
        )


def _schema(value: str | None) -> str:
    if not value or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        raise ProductSchemaError("Select an explicit native execution schema.")
    if value in {"pg_catalog", "information_schema"}:
        raise ProductSchemaError("System schemas cannot contain the native application.")
    return value


def _is_identity(table: str, column: str) -> bool:
    return (table == "taskonaut_users" and column == "id") or column in IDENTITY_COLUMNS


def register_application_models() -> None:
    for module in (
        "settings_models", "inference_usage", "pr_publications", "product_automation_models", "product_inference",
        "product_automation_context_models",
        "product_continuation_models",
        "product_slack_models",
        "product_memory_models",
        "product_automation_access_models",
        "product_credential_models",
        "product_memory_review_models",
        "product_drain_models",
        "product_github_models",
        "swarm_models",
        "delegation_models",
        "goal_models",
        "acceptance_models",
        "agent_graph_models",
        "notification_models",
        "product_machine_models",
        "product_mcp_models",
        "target_claim_models",
    ):
        import_module(f"{__package__}.{module}")


def _widen_identities(table, copy) -> None:
    for column in copy.columns:
        if _is_identity(table.name, column.name):
            column.type = String(512)


def application_metadata(schema: str, *, version: str = PRODUCT_SCHEMA_VERSION) -> MetaData:
    """The schema-qualified current ORM inventory; no runtime startup."""
    schema = _schema(schema)
    if version != PRODUCT_SCHEMA_VERSION:
        raise ProductSchemaError("Only the fresh baseline inventory is available.")
    register_application_models()
    metadata = MetaData()
    for table in Base.metadata.sorted_tables:
        if not table.name.startswith("taskonaut_"):
            raise ProductSchemaError("Unexpected table in the native application inventory.")
        copy = table.to_metadata(metadata, schema=schema)
        _widen_identities(table, copy)
    canonicalize_index_names(metadata)
    return metadata


def _ddl_index_name(index) -> str:
    """The exact identifier the PostgreSQL DDL compiler emits, after truncation."""
    statement = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    match = re.match(r"CREATE (?:UNIQUE )?INDEX (.+?) ON ", statement)
    if match is None:
        raise ProductSchemaError("Cannot derive the current index identifier.")
    return match.group(1).strip('"')


def _index_identity(table, index) -> str:
    where = {
        name: str(value) for name, value in dict(index.dialect_kwargs).items()
        if name in {"postgresql_where", "sqlite_where"}
    }
    return json.dumps(
        [table.schema, table.name, [column.name for column in index.columns], bool(index.unique), where],
        sort_keys=True, separators=(",", ":"),
    )


def canonicalize_index_names(metadata: MetaData) -> None:
    """Give every emitted index a unique final name for the actual schema length."""
    groups: dict[str, list[tuple[Table, Index]]] = {}
    for table in metadata.tables.values():
        for index in table.indexes:
            groups.setdefault(_ddl_index_name(index), []).append((table, index))
    used = {name for name, members in groups.items() if len(members) == 1}
    for members in groups.values():
        if len(members) == 1:
            continue
        for table, index in members:
            digest = hashlib.sha256(_index_identity(table, index).encode()).hexdigest()
            for length in (32, 40, 48, 56):
                candidate = f"ix_{digest[:length]}"
                if candidate not in used:
                    break
            else:
                raise ProductSchemaError("Cannot derive a unique current index identifier.")
            index.name = cast(Any, candidate)
            used.add(candidate)
    final = [
        _ddl_index_name(index) for table in metadata.tables.values() for index in table.indexes
    ]
    if len(final) != len(set(final)):
        raise ProductSchemaError("Current index identifiers are not unique for this schema length.")


def _manifest(metadata: MetaData) -> str:
    dialect = postgresql.dialect()
    ddl = dialect.ddl_compiler(dialect, None)
    document = [{
        "table": table.name,
        "columns": [{
            "name": column.name, "type": str(column.type.compile(dialect=dialect)),
            "nullable": column.nullable, "primary_key": column.primary_key,
            "server_default": ddl.get_column_default_string(column),
            "foreign_keys": sorted(key.target_fullname for key in column.foreign_keys),
        } for column in table.columns],
        "unique": sorted(
            sorted(column.name for column in constraint.columns)
            for constraint in table.constraints if isinstance(constraint, UniqueConstraint)
        ),
        "checks": sorted(
            [constraint.name or "", str(constraint.sqltext)]
            for constraint in table.constraints if isinstance(constraint, CheckConstraint)
        ),
        "indexes": sorted(
            [{
                "name": _ddl_index_name(index), "unique": bool(index.unique),
                "columns": [column.name for column in index.columns],
            } for index in table.indexes],
            key=lambda item: item["name"],
        ),
    } for table in metadata.sorted_tables]
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()


async def _has_table(connection: AsyncConnection, schema: str, table: str) -> bool:
    return await connection.run_sync(lambda conn: inspect(conn).has_table(table, schema=schema))


async def _seed_drain_bootstrap(connection: AsyncConnection, schema: str, metadata: MetaData) -> str:
    """Insert the untouched preactivation control row once; never overwrite one."""
    from .product_drain_models import bootstrap_state, is_bootstrap_state

    table = metadata.tables[f"{schema}.{DRAIN_STATE_TABLE}"]
    columns = (table.c.id, *(table.c[name] for name in DRAIN_STATE_COLUMNS))
    row = (await connection.execute(select(*columns).where(table.c.id == 1))).mappings().one_or_none()
    if row is None:
        await connection.execute(table.insert().values(**bootstrap_state()))
        return "seeded"
    if not is_bootstrap_state(dict(row)):
        raise ProductSchemaError(
            "The native maintenance control row is not the untouched preactivation bootstrap state."
        )
    return "already_seeded"


async def _install_guards(connection: AsyncConnection, schema: str, metadata: MetaData) -> None:
    """Create the current product-owned immutable trigger functions."""
    await connection.execute(text(
        f'CREATE OR REPLACE FUNCTION "{schema}"."{GRANT_TRIGGER}"() RETURNS trigger '
        f"LANGUAGE plpgsql AS $$ {GRANT_FUNCTION_BODY} $$"
    ))
    await connection.execute(text(
        f'CREATE OR REPLACE FUNCTION "{schema}"."{CAPTURE_TRIGGER}"() RETURNS trigger '
        f"LANGUAGE plpgsql AS $$ {CAPTURE_FUNCTION_BODY} $$"
    ))
    if f"{schema}.{GRANT_TABLE}" in metadata.tables:
        await connection.execute(text(
            f'CREATE TRIGGER "{GRANT_TRIGGER}" BEFORE UPDATE ON "{schema}"."{GRANT_TABLE}" '
            f'FOR EACH ROW EXECUTE FUNCTION "{schema}"."{GRANT_TRIGGER}"()'
        ))
    if f"{schema}.{AUTOMATION_CONTEXT_TABLE}" in metadata.tables:
        await connection.execute(text(
            f'CREATE TRIGGER "{AUTOMATION_CONTEXT_TRIGGER}" BEFORE UPDATE '
            f'ON "{schema}"."{AUTOMATION_CONTEXT_TABLE}" FOR EACH ROW '
            f'EXECUTE FUNCTION "{schema}"."{GRANT_TRIGGER}"()'
        ))
    if f"{schema}.{CAPTURE_TABLE}" in metadata.tables:
        await connection.execute(text(
            f'CREATE TRIGGER "{CAPTURE_TRIGGER}" BEFORE UPDATE OR DELETE '
            f'ON "{schema}"."{CAPTURE_TABLE}" FOR EACH ROW '
            f'EXECUTE FUNCTION "{schema}"."{CAPTURE_TRIGGER}"()'
        ))
    for table_name in IMMUTABLE_TABLES:
        if f"{schema}.{table_name}" not in metadata.tables:
            continue
        await connection.execute(text(
            f'CREATE TRIGGER "{table_name}_immutable" BEFORE UPDATE OR DELETE '
            f'ON "{schema}"."{table_name}" FOR EACH ROW '
            f'EXECUTE FUNCTION "{schema}"."{CAPTURE_TRIGGER}"()'
        ))


async def _verify(
    connection: AsyncConnection, schema: str, metadata: MetaData, *, version: str,
    structure: bool = True, receipt_required: bool = True,
) -> None:
    if receipt_required:
        if not await _has_table(connection, schema, RECEIPTS):
            raise ProductSchemaError("Native schema receipt is missing; run explicit provisioning first.")
        receipts = (await connection.execute(text(
            f'SELECT version,manifest FROM "{schema}"."{RECEIPTS}" ORDER BY version'
        ))).all()
        if receipts != [(version, _manifest(metadata))]:
            raise ProductSchemaError("Native schema version/manifest differs; review a new baseline.")
    if not structure:
        return
    dialect = postgresql.dialect()
    ddl = dialect.ddl_compiler(dialect, None)
    for table in metadata.sorted_tables:
        if not await _has_table(connection, schema, table.name):
            raise ProductSchemaError(f"Required native table is missing: {table.name}.")
        columns = await connection.run_sync(
            lambda conn, name=table.name: inspect(conn).get_columns(name, schema=schema)
        )
        actual = {column["name"]: column for column in columns}
        for column in table.columns:
            saved = actual.get(column.name)
            if saved is None or bool(saved["nullable"]) != column.nullable:
                raise ProductSchemaError(f"Native column is incompatible: {table.name}.{column.name}.")
            if _is_identity(table.name, column.name):
                kind = saved["type"]
                length = kind.length if isinstance(kind, String) else None
                if not isinstance(kind, (String, Text)) or (
                    length is not None and length < 512
                ):
                    raise ProductSchemaError(f"Canonical identity column is too narrow: {table.name}.{column.name}.")
            elif str(saved["type"].compile(dialect=dialect)) != str(column.type.compile(dialect=dialect)):
                raise ProductSchemaError(f"Native column type differs: {table.name}.{column.name}.")
            default = ddl.get_column_default_string(column)
            if default is not None and saved.get("default") != default:
                raise ProductSchemaError(f"Native column default differs: {table.name}.{column.name}.")
        primary = await connection.run_sync(
            lambda conn, name=table.name: inspect(conn).get_pk_constraint(name, schema=schema)
        )
        if set(primary["constrained_columns"]) != {column.name for column in table.primary_key.columns}:
            raise ProductSchemaError(f"Native primary key differs: {table.name}.")
        unique = await connection.run_sync(
            lambda conn, name=table.name: inspect(conn).get_unique_constraints(name, schema=schema)
        )
        unique_columns = {tuple(sorted(item["column_names"])) for item in unique}
        for constraint in table.constraints:
            if (
                isinstance(constraint, UniqueConstraint)
                and tuple(sorted(column.name for column in constraint.columns)) not in unique_columns
            ):
                raise ProductSchemaError(f"Native uniqueness constraint differs: {table.name}.")
        if table.name == "taskonaut_product_drain_state":
            checks = await connection.run_sync(
                lambda conn, name=table.name: inspect(conn).get_check_constraints(name, schema=schema)
            )
            singleton = next(
                (item for item in checks if item["name"] == "taskonaut_product_drain_singleton"), None,
            )
            if singleton is None or re.sub(r"[\s()]", "", singleton["sqltext"]) != "id=1":
                raise ProductSchemaError("The native maintenance singleton constraint differs.")
        indexes = await connection.run_sync(
            lambda conn, name=table.name: inspect(conn).get_indexes(name, schema=schema)
        )
        by_name = {index["name"]: index for index in indexes}
        for index in table.indexes:
            name = _ddl_index_name(index)
            saved_index = by_name.get(name)
            if (
                saved_index is None or bool(saved_index["unique"]) != index.unique
                or saved_index["column_names"] != [column.name for column in index.columns]
            ):
                raise ProductSchemaError(f"Required native index differs: {table.name}.{name}.")
        foreign = await connection.run_sync(
            lambda conn, name=table.name: inspect(conn).get_foreign_keys(name, schema=schema)
        )
        actual_keys = {
            (tuple(key["constrained_columns"]), key["referred_schema"] or schema,
             key["referred_table"], tuple(key["referred_columns"]))
            for key in foreign
        }
        for constraint in table.foreign_key_constraints:
            target = constraint.referred_table
            expected = (
                tuple(column.name for column in constraint.columns), target.schema or schema,
                target.name, tuple(element.column.name for element in constraint.elements),
            )
            if expected not in actual_keys:
                raise ProductSchemaError(f"Native foreign key differs: {table.name}.")
    required = [(GRANT_TABLE, GRANT_TRIGGER, 19, GRANT_TRIGGER, GRANT_FUNCTION_BODY)]
    if f"{schema}.{AUTOMATION_CONTEXT_TABLE}" in metadata.tables:
        required.append((AUTOMATION_CONTEXT_TABLE, AUTOMATION_CONTEXT_TRIGGER, 19, GRANT_TRIGGER, GRANT_FUNCTION_BODY))
    if f"{schema}.{CAPTURE_TABLE}" in metadata.tables:
        required.append((CAPTURE_TABLE, CAPTURE_TRIGGER, 27, CAPTURE_TRIGGER, CAPTURE_FUNCTION_BODY))
    for table_name in IMMUTABLE_TABLES:
        if f"{schema}.{table_name}" in metadata.tables:
            required.append((table_name, table_name + "_immutable", 27, CAPTURE_TRIGGER, CAPTURE_FUNCTION_BODY))
    for table_name, trigger_name, events, function_name, body in required:
        trigger = (await connection.execute(text(
            "SELECT t.tgtype,t.tgenabled::text AS tgenabled,p.proname,p.prosrc,pn.nspname AS function_schema "
            "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_namespace pn ON pn.oid=p.pronamespace "
            "WHERE n.nspname=:schema AND c.relname=:table AND t.tgname=:trigger "
            "AND NOT t.tgisinternal"
        ), {"schema": schema, "table": table_name, "trigger": trigger_name})).mappings().first()
        if (
            trigger is None or trigger["tgenabled"] not in {"O", "A"} or trigger["tgtype"] != events
            or trigger["function_schema"] != schema or trigger["proname"] != function_name
            or trigger["prosrc"].strip() != body
        ):
            raise ProductSchemaError(f"The immutable product-authority trigger is missing: {trigger_name}.")


async def verify_product_schema(
    engine: AsyncEngine, *, schema: str, version: str = PRODUCT_SCHEMA_VERSION,
) -> None:
    schema = _schema(schema)
    if engine.dialect.name != "postgresql":
        raise ProductSchemaError("Existing-product application schema requires PostgreSQL.")
    metadata = application_metadata(schema, version=version)
    async with engine.connect() as connection, connection.begin():
        await connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        await connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        await _verify(connection, schema, metadata, version=version)


async def _lock_native_schema(connection: AsyncConnection, schema: str) -> None:
    locked = await connection.scalar(text(
        "SELECT pg_try_advisory_xact_lock(hashtext(:name))"
    ), {"name": f"taskonaut-native-schema:{schema}"})
    if locked is not True:
        raise ProductSchemaError("Another native provisioning run owns this schema; wait for it to finish.")


async def _lock_writer(connection: AsyncConnection, source_schema: str) -> None:
    locked = await connection.scalar(text(
        "SELECT pg_try_advisory_xact_lock(726941, CAST(CAST(:source AS regnamespace) AS oid)::int)"
    ), {"source": source_schema})
    if locked is not True:
        raise ProductSchemaError("A product writer still owns the source schema; stop it before provisioning.")


async def upgrade_mcp_schema(
    engine: AsyncEngine, *, schema: str, source_schema: str | None,
    resuming: bool, record_intent: Callable[[], None],
) -> None:
    """Run only inside the stopped installation's maintenance fence."""
    from .product_mcp_models import PersonalMcpToken

    schema = _schema(schema)
    if engine.dialect.name != "postgresql" or (source_schema is not None and _schema(source_schema) == schema):
        raise ProductSchemaError("The offline upgrade requires a separate native PostgreSQL schema.")
    target = application_metadata(schema)
    token_table = target.tables[f"{schema}.{PersonalMcpToken.__tablename__}"]
    async with engine.begin() as connection:
        await connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        await _lock_native_schema(connection, schema)
        if source_schema is not None:
            await _lock_writer(connection, source_schema)
        if not await _has_table(connection, schema, RECEIPTS):
            raise ProductSchemaError("The native upgrade requires the original baseline receipt.")
        await connection.exec_driver_sql(f'LOCK TABLE "{schema}"."{RECEIPTS}" IN SHARE ROW EXCLUSIVE MODE')
        if await _has_table(connection, schema, token_table.name):
            if not resuming:
                raise ProductSchemaError("The personal MCP table already exists before the upgrade.")
            await _verify(connection, schema, target, version=PRODUCT_SCHEMA_VERSION)
            return

        source = application_metadata(schema)
        source.remove(source.tables[token_table.key])
        await connection.run_sync(lambda conn: reject_unmigrated_product_relations(conn, schema))
        await _verify(connection, schema, source, version=MCP_UPGRADE_SOURCE)
        if not resuming:
            record_intent()
        await connection.run_sync(token_table.create)
        await connection.execute(text(
            f'UPDATE "{schema}"."{RECEIPTS}" SET version=:version,manifest=:manifest '
            "WHERE version=:old AND manifest=:original"
        ), {"version": PRODUCT_SCHEMA_VERSION, "manifest": _manifest(target),
            "old": MCP_UPGRADE_SOURCE, "original": _manifest(source)})
        await _verify(connection, schema, target, version=PRODUCT_SCHEMA_VERSION)


async def provision_product_schema(
    engine: AsyncEngine, *, schema: str, source_schema: str | None = None,
    version: str = PRODUCT_SCHEMA_VERSION,
) -> str:
    """Create the empty baseline schema or re-verify the matching receipt."""
    schema = _schema(schema)
    if engine.dialect.name != "postgresql":
        raise ProductSchemaError("Existing-product application schema requires PostgreSQL.")
    if source_schema is not None:
        source_schema = _schema(source_schema)
        if source_schema == schema:
            raise ProductSchemaError("Provision a distinct PostgreSQL native schema; never modify the product source.")
    metadata = application_metadata(schema, version=version)
    manifest = _manifest(metadata)
    async with engine.begin() as connection:
        await _lock_native_schema(connection, schema)
        if source_schema is not None:
            source_exists = await connection.scalar(text(
                "SELECT to_regnamespace(:source) IS NOT NULL"
            ), {"source": source_schema})
            if source_exists:
                await _lock_writer(connection, source_schema)
        await connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        relation_count = await connection.scalar(text(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=:schema AND c.relkind IN ('r','p','v','m','S','f')"
        ), {"schema": schema})
        has_receipt = await _has_table(connection, schema, RECEIPTS)
        if relation_count and not has_receipt:
            raise ProductSchemaError(
                "The native schema is non-empty without a baseline receipt; refusing to adopt unreceipted relations."
            )
        if has_receipt:
            rows = (await connection.execute(text(
                f'SELECT version,manifest FROM "{schema}"."{RECEIPTS}" ORDER BY version'
            ))).all()
            if rows != [(version, manifest)]:
                raise ProductSchemaError("The native schema receipt differs from this baseline; refusing to adopt it.")
            await _verify(connection, schema, metadata, version=version)
            return version
        await connection.run_sync(metadata.create_all)
        await _seed_drain_bootstrap(connection, schema, metadata)
        await connection.execute(text(
            f'CREATE TABLE "{schema}"."{RECEIPTS}" '
            "(version TEXT PRIMARY KEY, manifest TEXT NOT NULL)"
        ))
        await _install_guards(connection, schema, metadata)
        await connection.execute(text(
            f'INSERT INTO "{schema}"."{RECEIPTS}" (version,manifest) VALUES (:version,:manifest)'
        ), {"version": version, "manifest": manifest})
        await _verify(connection, schema, metadata, version=version)
    return version


async def seed_maintenance_bootstrap(
    engine: AsyncEngine, *, schema: str, ready: Callable[[AsyncConnection], Awaitable[None]],
) -> str:
    """Seed the untouched control row into an already-receipted baseline.

    ``ready`` must prove the durable closed preactivation state on this same
    transaction, so a refused installation leaves no row behind. This never
    re-stamps a receipt and never adopts an unexpected control state.
    """
    schema = _schema(schema)
    if engine.dialect.name != "postgresql":
        raise ProductSchemaError("Existing-product application schema requires PostgreSQL.")
    metadata = application_metadata(schema)
    async with engine.begin() as connection:
        await _lock_native_schema(connection, schema)
        await _verify(connection, schema, metadata, version=PRODUCT_SCHEMA_VERSION)
        outcome = await _seed_drain_bootstrap(connection, schema, metadata)
        await ready(connection)
    return outcome
