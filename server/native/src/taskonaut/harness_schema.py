"""An explicit provisioning receipt for the pinned Harness PostgreSQL stores.

The stores still run their documented lazy, idempotent DDL on first use. This
module never patches SDK internals. Product startup verifies the provisioned
shape first, so a missing table or SDK upgrade requires an operator migration.
"""

import hashlib
import json
from importlib.metadata import version

import asyncpg
from asyncpg.pool import PoolConnectionProxy

PREVIOUS_VERSIONS = ("2.59.0", "0.59.0")
PREVIOUS_TABLES = (
    "agent_memory", "agent_memory_operations", "agent_memory_metadata", "plan_items",
    "step_persistence_runs", "step_persistence_events", "step_persistence_snapshots",
    "step_persistence_snapshot_keys", "step_persistence_tool_effects", "step_persistence_media",
    "step_persistence_messages",
)
TABLES = (*PREVIOUS_TABLES, "step_persistence_instructions")


async def shape(connection: asyncpg.Connection | PoolConnectionProxy, *, previous: bool = False) -> str:
    tables = PREVIOUS_TABLES if previous else TABLES
    columns = await connection.fetch("""
        SELECT table_name,column_name,ordinal_position,data_type,is_nullable,column_default,is_identity
        FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name=ANY($1::text[])
        ORDER BY table_name,ordinal_position
    """, list(tables))
    if {row["table_name"] for row in columns} != set(tables):
        raise ValueError("Harness schema is incomplete. Run the explicit native schema provisioning command.")
    metadata = [row for row in columns if row["table_name"] == "agent_memory"
                and row["column_name"] == "write_metadata"]
    if previous:
        if metadata or await connection.fetchval("SELECT to_regclass('step_persistence_instructions')"):
            raise ValueError("Unexpected partial Harness upgrade.")
    elif (len(metadata) != 1 or metadata[0]["data_type"] != "jsonb"
          or metadata[0]["is_nullable"] != "YES" or metadata[0]["column_default"] is not None):
        raise ValueError("Harness memory metadata differs from the required SDK column.")
    # Check content-addressed storage before issuing a receipt, including on a fresh install.
    content = {"step_persistence_messages": "message"}
    if not previous:
        content["step_persistence_instructions"] = "instructions"
    primary_keys = await connection.fetch("""
        SELECT t.relname,i.indisunique,i.indisvalid,i.indisready,i.indimmediate,am.amname,
               i.indnkeyatts,i.indnatts,pg_get_indexdef(i.indexrelid,1,true) AS key,
               i.indpred IS NULL AS unfiltered,i.indexprs IS NULL AS plain
        FROM pg_index i JOIN pg_class t ON t.oid=i.indrelid
        JOIN pg_namespace n ON n.oid=t.relnamespace
        JOIN pg_class idx ON idx.oid=i.indexrelid JOIN pg_am am ON am.oid=idx.relam
        WHERE n.nspname=current_schema() AND t.relname=ANY($1::text[]) AND i.indisprimary
    """, list(content))
    keys = {row["relname"]: tuple(row)[1:] for row in primary_keys}
    for table, field in content.items():
        actual = [
            (row["column_name"], row["data_type"], row["is_nullable"], row["column_default"], row["is_identity"])
            for row in columns if row["table_name"] == table
        ]
        if actual != [
            ("sha256", "text", "NO", None, "NO"), (field, "text", "NO", None, "NO"),
        ] or keys.get(table) != (True, True, True, True, "btree", 1, 1, "sha256", True, True):
            raise ValueError(f"Harness {field} schema differs from the required SDK columns/primary index.")
    indexes = await connection.fetch("""
        SELECT tablename,indexname,indexdef FROM pg_indexes
        WHERE schemaname=current_schema() AND tablename=ANY($1::text[])
        ORDER BY tablename,indexname
    """, list(tables))
    sequences = await connection.fetch("""
        SELECT sequencename,data_type,start_value,min_value,increment_by
        FROM pg_sequences WHERE schemaname=current_schema()
          AND sequencename IN ('agent_memory_versions','step_persistence_events_seq_seq',
            'step_persistence_snapshots_seq_seq')
        ORDER BY sequencename
    """)
    if len(sequences) != 3:
        raise ValueError("Harness schema sequences are incomplete.")
    encoded = json.dumps(
        [[dict(row) for row in rows] for rows in (columns, indexes, sequences)],
        sort_keys=True, default=str,
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


async def verify(pool: asyncpg.Pool, *, upgrade: bool = False) -> None:
    async with pool.acquire() as connection, connection.transaction(readonly=not upgrade):
        exists = await connection.fetchval(
            "SELECT to_regclass(quote_ident(current_schema()) || '.taskonaut_harness_schema')",
        )
        if exists is None:
            raise ValueError("Harness schema has not been provisioned. Run the native migration command.")
        if upgrade:
            await connection.execute("SET LOCAL lock_timeout = '5s'")
            await connection.execute("LOCK TABLE taskonaut_harness_schema IN SHARE ROW EXCLUSIVE MODE")
        receipt = await connection.fetchrow("SELECT * FROM taskonaut_harness_schema WHERE id=1")
        if receipt is None:
            raise ValueError("Harness schema receipt is missing.")
        installed = receipt["sdk_version"], receipt["harness_version"]
        current = version("pydantic-ai"), version("pydantic-ai-harness")
        if upgrade and installed == PREVIOUS_VERSIONS and current == ("2.84.0", "1.0.0"):
            from .product_drain import TERMINAL_TURNS

            if receipt["shape"] != await shape(connection, previous=True):
                raise ValueError("Harness schema differs from its pre-upgrade receipt.")
            if await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM taskonaut_turns WHERE status <> ALL($1::text[]))",
                list(TERMINAL_TURNS),
            ):
                raise ValueError("Finish all turns on the previous SDK before upgrading Harness.")
            await connection.execute("""
                ALTER TABLE agent_memory ADD COLUMN write_metadata JSONB;
                CREATE INDEX agent_memory_path_idx ON agent_memory (path COLLATE "C");
                CREATE TABLE step_persistence_instructions (sha256 TEXT PRIMARY KEY, instructions TEXT NOT NULL);
            """)
            await connection.execute("""
                UPDATE taskonaut_harness_schema SET sdk_version=$1, harness_version=$2, shape=$3 WHERE id=1
            """, *current, await shape(connection))
        elif installed != current or receipt["shape"] != await shape(connection):
            raise ValueError("Harness schema/version differs from its reviewed provisioning receipt.")


async def record(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as connection, connection.transaction():
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS taskonaut_harness_schema (
                id INTEGER PRIMARY KEY CHECK(id=1), sdk_version TEXT NOT NULL,
                harness_version TEXT NOT NULL, shape TEXT NOT NULL
            )
        """)
        await connection.execute("""
            INSERT INTO taskonaut_harness_schema VALUES (1,$1,$2,$3)
            ON CONFLICT(id) DO UPDATE SET sdk_version=excluded.sdk_version,
                harness_version=excluded.harness_version,shape=excluded.shape
        """, version("pydantic-ai"), version("pydantic-ai-harness"), await shape(connection))
