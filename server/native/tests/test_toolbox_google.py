import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.connector_errors import ConnectorError
from app.mcp_tools import TOOLBOX_EXECUTE, MCPToolArgs
from app.toolbox import Toolbox, envelope
from app.toolbox_google import PROFILES
from app.toolbox_managed import read_rows, sql_tool
from app.toolbox_models import ManagedInput, ManagedSource, ToolboxPublish
from pydantic import ValidationError


def options(profile):
    return {f.key: f.default or f"selected_{f.key}" for f in profile.fields}


class GoogleProfilesTest(unittest.TestCase):
    def test_predefined_reads_have_fixed_arguments(self):
        for engine, profile in PROFILES.items():
            with self.subTest(engine=engine):
                values = options(profile)
                source = profile.configure(values, "not-a-credential")
                self.assertTrue(profile.google)
                self.assertEqual(profile.group, "cloud")
                self.assertEqual(source["type"], engine.replace("_", "-"))
                self.assertNotIn("not-a-credential", repr(source))
                self.assertTrue(profile.reads)
                for read in profile.reads:
                    tool = read.tool(values)
                    self.assertTrue(tool["type"])
                    self.assertNotIn("parameters", tool)
                    self.assertIsInstance(read.arguments(values), dict)
                    self.assertFalse({"kind", "name", "source", "description"} & tool.keys())

    def test_bigquery_scopes_metadata_and_limits_sample(self):
        profile = PROFILES["bigquery"]
        values = {"project": "my-project", "dataset": "sales", "table": "orders"}
        source = profile.configure(values, "")
        self.assertEqual(source["allowedDatasets"], ["sales"])
        self.assertIs(source["readOnly"], True)
        self.assertEqual(source["maxQueryResultRows"], 50)
        self.assertEqual(source["maximumBytesBilled"], 1073741824)
        tables, table, sample = profile.reads
        self.assertEqual(tables.arguments(values), {"project": "my-project", "dataset": "sales", "limit": 100})
        self.assertEqual(table.arguments(values), {"project": "my-project", "dataset": "sales", "table": "orders"})
        self.assertEqual(sample.tool(values)["statement"], "SELECT * FROM `my-project.sales.orders` LIMIT 50")
        self.assertEqual(sample.arguments(values), {})

    def test_managed_input_rejects_invalid_identifiers_and_choices(self):
        cases = (
            ("bigquery", {"project": "p", "dataset": "d", "table": "orders` WHERE true; DELETE"}),
            ("alloydb_admin", {"project": "p", "location": "-", "cluster": "c"}),
            ("spanner", {"project": "p", "instance": "i", "database": "d", "dialect": "other"}),
        )
        with patch("app.toolbox_catalog.profiles", return_value=PROFILES):
            for engine, values in cases:
                with self.subTest(engine=engine), self.assertRaises(ValidationError):
                    ManagedInput(engine=engine, options=values)

    def test_selected_resource_arguments(self):
        for engine, read_name, expected in (
            ("alloydb_admin", "list_instances", {"project": "p", "location": "r", "cluster": "c"}),
            ("cloud_sql_admin", "list_databases", {"project": "p", "instance": "i"}),
            ("cloud_storage", "list_objects", {"bucket": "b", "max_results": 100}),
        ):
            with self.subTest(engine=engine):
                profile = PROFILES[engine]
                values = {**options(profile), "project": "p", "location": "r", "cluster": "c",
                          "instance": "i", "bucket": "b"}
                read = next(item for item in profile.reads if item.name == read_name)
                self.assertEqual(read.arguments(values), expected)

    def test_firestore_default_database_and_bounded_collection_read(self):
        profile = PROFILES["firestore"]
        values = {"project": "project", "database": "", "collection": "users"}
        self.assertEqual(profile.configure(values, ""), {"type": "firestore", "project": "project"})
        self.assertEqual(profile.reads[1].arguments(values), {
            "collectionPath": "users", "filters": [], "orderBy": "", "limit": 50, "analyzeQuery": False,
        })

    def test_consumer_executes_only_fixed_sample(self):
        values = {"project": "my-project", "dataset": "sales", "table": "orders"}

        async def execute(source, tool, arguments):
            self.assertEqual(tool, {"type": "bigquery-sql",
                                    "statement": "SELECT * FROM `my-project.sales.orders` LIMIT 50"})
            self.assertEqual(arguments, {})
            return [{"id": 1}]

        with patch("app.toolbox_catalog.profiles", return_value=PROFILES), \
             patch("app.toolbox_managed.profiles", return_value=PROFILES), \
             patch("app.toolbox_managed._execute", side_effect=execute):
            source = ManagedSource(engine="bigquery", options=values, credential="secret")
            self.assertEqual(asyncio.run(read_rows(source, "sample_table", {})), [{"id": 1}])
            with self.assertRaises(ConnectorError):
                asyncio.run(read_rows(source, "sample_table", {"sql": "DELETE"}))


class BigQueryExecutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_successful_statement_without_rows_confirms_dispatch(self):
        source = ManagedSource(engine="bigquery", options={"project": "p", "dataset": "sales", "table": "orders"},
                               credential="synthetic-key")
        config = ToolboxPublish(source=ManagedInput(**source.model_dump()), tools=[sql_tool(source)], generation=1)
        adapter = Toolbox(None)
        adapter.lifecycle = AsyncMock()
        process = Mock(returncode=0)
        process.stdin.drain = AsyncMock()
        process.stdout.readline = AsyncMock(side_effect=[
            b'{"id":1,"result":{}}',
            b'{"id":2,"result":{"content":[{"type":"text","text":"Query executed successfully and returned no content."}]}}',
        ])
        request = MCPToolArgs(method="tools/call", name="execute_sql", arguments={"sql": "CREATE TABLE sales.t (id INT64)"})
        with (patch("app.toolbox_managed.binary_path", return_value="/toolbox"),
              patch("app.toolbox_managed._google_account", return_value={}),
              patch("app.toolbox_managed.asyncio.create_subprocess_exec", return_value=process)):
            result = await adapter.dispatch(envelope(config, source), request, "test", operation=TOOLBOX_EXECUTE)
        self.assertEqual(result["structuredContent"]["rows"], [{"value": "Query executed successfully and returned no content."}])
        adapter.lifecycle.claim.assert_awaited_once()
        adapter.lifecycle.observe.assert_awaited_once_with("confirmed", "acknowledged_identity", None)


if __name__ == "__main__":
    unittest.main()
