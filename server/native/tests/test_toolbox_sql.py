import os
import unittest
from unittest.mock import AsyncMock, patch

from app.connector_errors import ConnectorError
from app.toolbox_catalog import POSTGRES
from app.toolbox_managed import execute_sql, query, relations
from app.toolbox_models import ManagedInput, ManagedSource, Query, QueryParameter, Relation
from app.toolbox_sql import PROFILES
from pydantic import ValidationError

ALL_PROFILES = {"postgres": POSTGRES, **PROFILES}
SECRET = "synthetic-test-credential"

EXPECTED_SOURCE_KEYS = {
    "mysql": {"type", "host", "port", "database", "user", "password", "queryTimeout", "queryParams"},
    "mssql": {"type", "host", "port", "database", "user", "password", "encrypt"},
    "oracle": {"type", "host", "port", "serviceName", "user", "password", "useOCI"},
    "firebird": {"type", "host", "port", "database", "user", "password"},
    "clickhouse": {"type", "host", "port", "database", "user", "password", "protocol", "secure"},
    "snowflake": {"type", "account", "user", "password", "database", "schema", "warehouse", "role"},
    "trino": {"type", "host", "port", "user", "password", "catalog", "schema", "queryTimeout", "sslEnabled"},
    "mindsdb": {"type", "host", "port", "user", "password", "database", "queryTimeout", "queryParams"},
    "cockroachdb": {"type", "host", "port", "user", "password", "database", "queryParams", "maxRetries",
                    "retryBaseDelay", "readOnlyMode", "enableWriteMode", "maxRowLimit", "queryTimeoutSec",
                    "enableTelemetry"},
    "tidb": {"type", "host", "port", "database", "user", "password", "ssl"},
    "singlestore": {"type", "host", "port", "user", "password", "database", "queryTimeout", "connectionParams"},
    "oceanbase": {"type", "host", "port", "user", "password", "database", "queryTimeout"},
    "yugabytedb": {"type", "host", "port", "user", "password", "database"},
}

EXPECTED_SQL = {
    "mysql": ("mysql-sql", "?", "limit", "`", ["?", "?"]),
    "mssql": ("mssql-sql", "@first", "top", "[", ["@first", "@second"]),
    "oracle": ("oracle-sql", ":1", "fetch", '"', [":1", ":2"]),
    "firebird": ("firebird-sql", "?", "fetch", '"', ["?", "?"]),
    "clickhouse": ("clickhouse-sql", "?", "limit", "`", ["?", "?"]),
    "snowflake": ("snowflake-sql", "?", "limit", '"', ["?", "?"]),
    "trino": ("trino-sql", "?", "limit", '"', ["?", "?"]),
    "mindsdb": ("mysql-sql", "?", "limit", "`", ["?", "?"]),
    "cockroachdb": ("cockroachdb-sql", "$1", "limit", '"', ["$1", "$2"]),
    "tidb": ("tidb-sql", "?", "limit", "`", ["?", "?"]),
    "singlestore": ("singlestore-sql", "?", "limit", "`", ["?", "?"]),
    "oceanbase": ("oceanbase-sql", "?", "limit", "`", ["?", "?"]),
    "yugabytedb": ("yugabytedb-sql", "$1", "limit", '"', ["$1", "$2"]),
}

EXPECTED_QUERY = {
    "mysql": "SELECT `id`, `label` FROM `public`.`items` WHERE `id` = ? LIMIT 100",
    "mssql": "SELECT TOP 100 [id], [label] FROM [public].[items] WHERE [id] = @item",
    "oracle": 'SELECT "id", "label" FROM "public"."items" WHERE "id" = :1 FETCH FIRST 100 ROWS ONLY',
    "firebird": 'SELECT "id", "label" FROM "items" WHERE "id" = ? FETCH FIRST 100 ROWS ONLY',
    "clickhouse": "SELECT `id`, `label` FROM `public`.`items` WHERE `id` = ? LIMIT 100",
    "snowflake": 'SELECT "id", "label" FROM "public"."items" WHERE "id" = ? LIMIT 100',
    "trino": 'SELECT "id", "label" FROM "public"."items" WHERE "id" = ? LIMIT 100',
    "mindsdb": "SELECT `id`, `label` FROM `public`.`items` WHERE `id` = ? LIMIT 100",
    "cockroachdb": 'SELECT "id", "label" FROM "public"."items" WHERE "id" = $1 LIMIT 100',
    "tidb": "SELECT `id`, `label` FROM `public`.`items` WHERE `id` = ? LIMIT 100",
    "singlestore": "SELECT `id`, `label` FROM `public`.`items` WHERE `id` = ? LIMIT 100",
    "oceanbase": "SELECT `id`, `label` FROM `public`.`items` WHERE `id` = ? LIMIT 100",
    "yugabytedb": 'SELECT "id", "label" FROM "public"."items" WHERE "id" = $1 LIMIT 100',
}


def options(profile):
    return {f.key: f.default or "selected" for f in profile.fields}


def item_query(**overrides):
    data = {"name": "items", "description": "Read items", "schema_name": "public", "table": "items",
            "columns": ["id", "label"], "parameters": [QueryParameter(name="item", column="id", type="integer")]}
    data.update(overrides)
    return Query(**data)


def managed_source(engine, values, secret=SECRET):
    with patch("app.toolbox_catalog.profiles", return_value=ALL_PROFILES):
        return ManagedSource(engine=engine, options=values, credential=secret)


class SqlProfilesTest(unittest.TestCase):
    def test_profiles_declare_bounded_native_sources_and_sql(self):
        self.assertEqual(set(PROFILES), set(EXPECTED_SOURCE_KEYS))
        labels = {"host", "port", "database", "username", "tls", "service", "account", "schema",
                  "warehouse", "role", "catalog"}
        for engine, profile in PROFILES.items():
            with self.subTest(engine=engine):
                values = options(profile)
                source = profile.configure(values, SECRET)
                self.assertEqual(set(source), EXPECTED_SOURCE_KEYS[engine])
                self.assertEqual(source["type"], "mysql" if engine == "mindsdb" else engine)
                self.assertEqual(source["password"], SECRET)
                self.assertNotIn("kind", source)
                self.assertNotIn("name", source)
                self.assertTrue({f.key for f in profile.fields} <= labels)
                self.assertIn(profile.group, ("sql", "analytics", "distributed"))
                self.assertFalse(profile.google)
                sql = profile.sql
                self.assertIsNotNone(sql)
                tool, placeholder, limit, quote, two = EXPECTED_SQL[engine]
                self.assertEqual(sql.tool, tool)
                self.assertEqual(sql.placeholder(1, "first", "integer"), placeholder)
                self.assertEqual([sql.placeholder(1, "first", "integer"),
                                  sql.placeholder(2, "second", "string")], two)
                self.assertEqual(sql.limit, limit)
                self.assertEqual(sql.quote, quote)
                metadata = sql.metadata.lower()
                for column in ("table_schema", "table_name", "column_name"):
                    self.assertIn(column, metadata)
                if limit == "top":
                    self.assertTrue(metadata.startswith("select top 10000"))
                elif limit == "fetch":
                    self.assertIn("fetch first 10000 rows only", metadata)
                else:
                    self.assertIn("limit 10000", metadata)

    def test_configure_emits_exact_native_mappings(self):
        values = {name: options(profile) for name, profile in PROFILES.items()}
        mysql = PROFILES["mysql"]
        self.assertEqual(mysql.configure({**values["mysql"], "tls": "disable"}, SECRET)["queryParams"], {"tls": "false"})
        self.assertEqual(mysql.configure({**values["mysql"], "tls": "preferred"}, SECRET)["queryParams"], {"tls": "preferred"})
        self.assertEqual(mysql.configure({**values["mysql"], "tls": "require"}, SECRET)["queryParams"], {"tls": "true"})
        self.assertEqual(mysql.configure(values["mysql"], SECRET)["queryTimeout"], "10s")

        mssql = PROFILES["mssql"]
        self.assertEqual(mssql.configure({**values["mssql"], "tls": "disable"}, SECRET)["encrypt"], "disable")
        self.assertEqual(mssql.configure({**values["mssql"], "tls": "require"}, SECRET)["encrypt"], "true")
        self.assertEqual(mssql.configure({**values["mssql"], "tls": "strict"}, SECRET)["encrypt"], "strict")

        oracle = PROFILES["oracle"]
        source = oracle.configure({**values["oracle"], "port": "1521"}, SECRET)
        self.assertEqual(source["port"], 1521)
        self.assertIs(source["useOCI"], False)
        self.assertNotIn("connectionString", source)
        for key in ("tnsAlias", "tnsAdmin", "walletLocation"):
            self.assertNotIn(key, source)

        clickhouse = PROFILES["clickhouse"]
        self.assertEqual(clickhouse.configure({**values["clickhouse"], "tls": "disable"}, SECRET)["protocol"], "http")
        self.assertIs(clickhouse.configure({**values["clickhouse"], "tls": "disable"}, SECRET)["secure"], False)
        self.assertEqual(clickhouse.configure({**values["clickhouse"], "tls": "require"}, SECRET)["protocol"], "https")
        self.assertIs(clickhouse.configure({**values["clickhouse"], "tls": "require"}, SECRET)["secure"], True)

        cockroach = PROFILES["cockroachdb"]
        source = cockroach.configure({**values["cockroachdb"], "tls": "require"}, SECRET)
        self.assertEqual(source["queryParams"], {"sslmode": "require", "connect_timeout": "5"})
        self.assertIs(source["readOnlyMode"], True)
        self.assertIs(source["enableWriteMode"], False)
        self.assertEqual(source["maxRowLimit"], 100)
        self.assertEqual(source["queryTimeoutSec"], 10)

        tidb = PROFILES["tidb"]
        self.assertIs(tidb.configure({**values["tidb"], "tls": "disable"}, SECRET)["ssl"], False)
        self.assertIs(tidb.configure({**values["tidb"], "tls": "require"}, SECRET)["ssl"], True)

        singlestore = PROFILES["singlestore"]
        self.assertEqual(singlestore.configure({**values["singlestore"], "tls": "require"}, SECRET)["connectionParams"],
                         {"tls": "true"})

        snowflake = PROFILES["snowflake"]
        source = snowflake.configure({"account": "acct", "database": "db", "schema": "sc", "username": "user",
                                      "warehouse": "", "role": ""}, SECRET)
        self.assertEqual(source["warehouse"], "COMPUTE_WH")
        self.assertEqual(source["role"], "PUBLIC")

        trino = PROFILES["trino"]
        source = trino.configure({**values["trino"], "tls": "require"}, SECRET)
        self.assertIs(source["sslEnabled"], True)
        self.assertEqual(source["user"], values["trino"]["username"])
        self.assertEqual(source["queryTimeout"], "10s")

        for engine in ("firebird", "oceanbase", "yugabytedb"):
            self.assertEqual(PROFILES[engine].configure(values[engine], SECRET)["type"], engine)

    def test_trino_password_requires_tls(self):
        values = options(PROFILES["trino"])
        with self.assertRaises(ValidationError):
            ManagedInput(engine="trino", options={**values, "tls": "disable"})

    def test_mindsdb_excludes_system_databases_from_new_and_saved_sources(self):
        values = options(PROFILES["mindsdb"])
        for database in ("INFORMATION_SCHEMA", "mysql", "Performance_Schema", "sys"):
            for model in (ManagedInput, ManagedSource):
                with self.subTest(database=database, model=model), self.assertRaisesRegex(ValidationError, "non-system"):
                    model(engine="mindsdb", options={**values, "database": database}, credential=SECRET)

    def test_oceanbase_tenant_is_part_of_the_login(self):
        values = options(PROFILES["oceanbase"])
        source = ManagedInput(engine="oceanbase", options={**values, "username": "reader@shop"})
        self.assertEqual(PROFILES["oceanbase"].configure(source.options, SECRET)["user"], "reader@shop")
        for username in ("@shop", "reader@", "reader@one@two", "reader@shop/db"):
            with self.subTest(username=username), self.assertRaises(ValidationError):
                ManagedInput(engine="oceanbase", options={**values, "username": username})

    def test_managed_input_validates_options(self):
        with patch("app.toolbox_catalog.profiles", return_value=ALL_PROFILES):
            for engine, profile in PROFILES.items():
                with self.subTest(engine=engine):
                    valid = options(profile)
                    self.assertEqual(ManagedInput(engine=engine, options=valid).options, valid)
                    with self.assertRaises(ValidationError):
                        ManagedInput(engine=engine, options={**valid, "connection_string": "postgres://user@host/db"})
                    for field in profile.fields:
                        with self.subTest(engine=engine, field=field.key):
                            bad = dict(valid)
                            if field.choices:
                                bad[field.key] = "unsupported"
                            elif field.key == "port":
                                bad[field.key] = "70000"
                            elif field.key == "host":
                                bad[field.key] = "https://host/path"
                            else:
                                bad[field.key] = "/etc/passwd"
                            with self.assertRaises(ValidationError):
                                ManagedInput(engine=engine, options=bad)

    def test_oracle_execute_sql_uses_the_account_instead_of_a_read_only_transaction(self):
        import asyncio

        source = managed_source("oracle", options(PROFILES["oracle"]))
        args = {"sql": "UPDATE items SET label = 'sent' WHERE id = 42"}
        claim = AsyncMock()
        with patch("app.toolbox_managed._execute") as run:
            asyncio.run(execute_sql(source, args, before_call=claim))
        run.assert_awaited_once_with(source, {"type": "oracle-execute-sql", "readOnly": False},
                                     args, before_call=claim)

    def test_query_builder_uses_dialect_contract(self):
        import asyncio

        async def run():
            with patch("app.toolbox_managed.profiles", return_value=ALL_PROFILES):
                for engine, profile in PROFILES.items():
                    with self.subTest(engine=engine):
                        source = managed_source(engine, options(profile))
                        execute = AsyncMock(return_value=[])
                        relation = Relation(schema_name="public", table="items", columns=["id", "label"])
                        with patch("app.toolbox_managed.relations", AsyncMock(return_value=[relation])), \
                             patch("app.toolbox_managed._run", execute):
                            rows = await query(source, item_query(), {"item": 1})
                        self.assertEqual(rows, [])
                        execute.assert_awaited_once_with(
                            source, EXPECTED_QUERY[engine],
                            [{"name": "item", "type": "integer", "description": "Equality value"}],
                            {"item": 1})

        asyncio.run(run())


def mysql_source(secret=None):
    values = {
        "host": os.environ.get("TOOLBOX_TEST_HOST", "127.0.0.1"),
        "port": os.environ["TOOLBOX_TEST_MYSQL_PORT"],
        "database": os.environ.get("TOOLBOX_TEST_MYSQL_DATABASE", "taskonaut"),
        "username": os.environ.get("TOOLBOX_TEST_MYSQL_USERNAME", "toolbox"),
        "tls": "disable",
    }
    return values, secret or os.environ["TOOLBOX_TEST_MYSQL_PASSWORD"]


def clickhouse_source(secret=None):
    values = {
        "host": os.environ.get("TOOLBOX_TEST_HOST", "127.0.0.1"),
        "port": os.environ["TOOLBOX_TEST_CLICKHOUSE_PORT"],
        "database": os.environ.get("TOOLBOX_TEST_CLICKHOUSE_DATABASE", "analytics"),
        "username": os.environ.get("TOOLBOX_TEST_CLICKHOUSE_USERNAME", "toolbox"),
        "tls": "disable",
    }
    return values, secret or os.environ["TOOLBOX_TEST_CLICKHOUSE_PASSWORD"]


class SqlIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.environ.get("TOOLBOX_TEST_MINDSDB_PORT"), "requires isolated MindsDB and official Toolbox")
    async def test_mindsdb_discovers_only_selected_integration_and_filters_rows(self):
        source = ManagedSource(
            engine="mindsdb", credential=os.environ["TOOLBOX_TEST_MINDSDB_PASSWORD"],
            options={
                "host": os.environ.get("TOOLBOX_TEST_HOST", "127.0.0.1"),
                "port": os.environ["TOOLBOX_TEST_MINDSDB_PORT"], "username": "reader", "database": "shop",
            },
        )
        self.assertEqual({r.schema_name for r in await relations(source)}, {"shop"})
        self.assertEqual(await query(source, item_query(schema_name="shop"), {"item": 1}), [{"id": 1, "label": "hello"}])

    @unittest.skipUnless(os.environ.get("TOOLBOX_TEST_COCKROACH_PORT"), "requires isolated CockroachDB and official Toolbox")
    async def test_cockroach_read_only_source_keeps_generated_selects(self):
        source = ManagedSource(
            engine="cockroachdb", credential=os.environ["TOOLBOX_TEST_COCKROACH_PASSWORD"],
            options={
                "host": os.environ.get("TOOLBOX_TEST_HOST", "127.0.0.1"),
                "port": os.environ["TOOLBOX_TEST_COCKROACH_PORT"],
                "username": "reader", "database": "shop", "tls": "require",
            },
        )
        self.assertEqual(await query(source, item_query(), {"item": 1}), [{"id": 1, "label": "hello"}])

    async def check_database(self, engine, values, secret, schema):
        with patch("app.toolbox_catalog.profiles", return_value=ALL_PROFILES), \
             patch("app.toolbox_managed.profiles", return_value=ALL_PROFILES):
            source = ManagedSource(engine=engine, options=values, credential=secret)
            found = await relations(source)
            relation = next(r for r in found if r.schema_name == schema and r.table == "items")
            self.assertEqual(relation.columns, ["id", "label"])
            self.assertEqual(await query(source, item_query(schema_name=schema), {"item": 1}),
                             [{"id": 1, "label": "hello"}])
            self.assertEqual(await query(source, item_query(schema_name=schema), {"item": 999}), [])
            self.assertEqual(len(await query(source, item_query(schema_name=schema, parameters=[]), {})), 100)
            text_query = item_query(schema_name=schema,
                                    parameters=[QueryParameter(name="label", column="label", type="string")])
            self.assertEqual(await query(source, text_query, {"label": "' OR TRUE --"}), [])
            with self.assertRaises(ConnectorError):
                await query(source, item_query(schema_name=schema), {"item": "1 OR 1=1"})
            with self.assertRaises(ConnectorError):
                await query(source, item_query(schema_name=schema, columns=["missing"]), {"item": 1})
            with self.assertRaises(ConnectorError):
                await query(source, item_query(schema_name=schema, table="missing"), {"item": 1})
            bad = ManagedSource(engine=engine, options=values, credential="${HOME}")
            with self.assertRaises(ConnectorError):
                await relations(bad)

    @unittest.skipUnless(os.environ.get("TOOLBOX_TEST_MYSQL_PORT"), "requires isolated MySQL and official Toolbox")
    async def test_real_mysql(self):
        values, secret = mysql_source()
        await self.check_database("mysql", values, secret, values["database"])

    @unittest.skipUnless(os.environ.get("TOOLBOX_TEST_CLICKHOUSE_PORT"),
                         "requires isolated ClickHouse and official Toolbox")
    async def test_real_clickhouse(self):
        values, secret = clickhouse_source()
        await self.check_database("clickhouse", values, secret, values["database"])


if __name__ == "__main__":
    unittest.main()
