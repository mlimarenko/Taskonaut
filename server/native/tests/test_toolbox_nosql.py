"""Tests for fixed read-only NoSQL Toolbox profiles."""

import unittest

from app.toolbox_nosql import PROFILES

FORBIDDEN_TOOL_KEYS = {"kind", "name", "source", "description"}

GROUPS = {
    "redis": "cache", "valkey": "cache",
    "mongodb": "documents", "couchbase": "documents",
    "neo4j": "graph", "falkordb": "graph", "dgraph": "graph",
    "cassandra": "distributed", "scylladb": "distributed",
    "elasticsearch": "search",
}


def _options(profile):
    return {field.key: field.default or "selected_" + field.key for field in profile.fields}


class ToolboxNoSqlProfileTests(unittest.TestCase):
    def test_profiles_cover_all_engines(self):
        self.assertEqual(set(PROFILES), set(GROUPS))

    def test_each_profile_emits_a_native_source(self):
        for engine, profile in PROFILES.items():
            with self.subTest(engine=engine):
                options = _options(profile)
                source = profile.configure(options, "secret-value")
                self.assertEqual(source["type"], engine, source)
                self.assertNotIn("kind", source)
                self.assertNotIn("name", source)
                self.assertNotIn("description", source)
                self.assertNotIn("source", source)
                self.assertTrue(profile.reads, engine)
                for read in profile.reads:
                    tool = read.tool(options)
                    self.assertTrue(tool.get("type"), (engine, read.name))
                    self.assertFalse(FORBIDDEN_TOOL_KEYS & tool.keys(), (engine, read.name, tool))
                    self.assertEqual(read.arguments(options), {}, (engine, read.name))
                if profile.probe is not None:
                    probe_tool = profile.probe.tool(options)
                    self.assertFalse(FORBIDDEN_TOOL_KEYS & probe_tool.keys())

    def test_probe_only_for_cache_engines(self):
        self.assertEqual(PROFILES["redis"].probe.name, "ping")
        self.assertEqual(PROFILES["valkey"].probe.name, "ping")
        for engine in ("mongodb", "neo4j", "falkordb", "elasticsearch", "cassandra", "scylladb", "couchbase", "dgraph"):
            self.assertIsNone(PROFILES[engine].probe, engine)

    def test_group_and_fields(self):
        self.assertEqual(PROFILES["redis"].group, "cache")
        self.assertEqual(PROFILES["mongodb"].group, "documents")
        self.assertEqual(PROFILES["neo4j"].group, "graph")
        self.assertEqual(PROFILES["cassandra"].group, "distributed")
        self.assertEqual(PROFILES["elasticsearch"].group, "search")
        redis_keys = {f.key for f in PROFILES["redis"].fields}
        self.assertIn("key", redis_keys)
        self.assertIn("tls", redis_keys)
        self.assertIn("host", redis_keys)
        self.assertIn("port", redis_keys)
        self.assertIn("database", redis_keys)
        valkey_keys = {f.key for f in PROFILES["valkey"].fields}
        self.assertNotIn("tls", valkey_keys)
        mongo_keys = {f.key for f in PROFILES["mongodb"].fields}
        self.assertIn("collection", mongo_keys)
        self.assertIn("key", mongo_keys)
        es_keys = {f.key for f in PROFILES["elasticsearch"].fields}
        self.assertIn("index", es_keys)
        cass_keys = {f.key for f in PROFILES["cassandra"].fields}
        self.assertIn("table", cass_keys)
        cb_keys = {f.key for f in PROFILES["couchbase"].fields}
        self.assertIn("document", cb_keys)

    def test_optional_fields_are_optional(self):
        for engine in ("redis", "valkey", "falkordb"):
            profile = PROFILES[engine]
            for field in profile.fields:
                if field.key in ("username",):
                    self.assertFalse(field.required, (engine, field.key))

    def test_redis_and_valkey_reads_use_get(self):
        options = _options(PROFILES["redis"]) | {"key": "mykey"}
        tool = PROFILES["redis"].reads[0].tool(options)
        self.assertEqual(tool["commands"], [["GET", "mykey"]])
        probe = PROFILES["redis"].probe.tool(options)
        self.assertEqual(probe["commands"], [["PING"]])
        voptions = _options(PROFILES["valkey"]) | {"key": "mykey"}
        self.assertEqual(PROFILES["valkey"].reads[0].tool(voptions)["commands"], [["GET", "mykey"]])

    def test_redis_and_valkey_database_are_int(self):
        for engine in ("redis", "valkey"):
            source = PROFILES[engine].configure(
                {"host": "h", "port": "16379", "database": "2", "key": "k"}, "p")
            self.assertIsInstance(source["database"], int)
            self.assertEqual(source["database"], 2)

    def test_mongodb_source_encodes_password(self):
        options = {
            "host": "mydb", "port": "27017", "database": "app",
            "username": "app-user", "tls": "disable", "collection": "users", "key": "doc1",
        }
        source = PROFILES["mongodb"].configure(options, "s3cr3t")
        from urllib.parse import quote
        self.assertIn(quote("app-user", safe=""), source["uri"])
        self.assertIn(quote("s3cr3t", safe=""), source["uri"])
        self.assertIn("authSource=app", source["uri"])
        self.assertNotIn("+srv", source["uri"])
        tool = PROFILES["mongodb"].reads[0].tool(options)
        self.assertEqual(tool["collection"], "users")
        self.assertIn('"doc1"', tool["filterPayload"])

    def test_elasticsearch_read_targets_configured_index(self):
        options = _options(PROFILES["elasticsearch"]) | {"index": "logs"}
        tool = PROFILES["elasticsearch"].reads[0].tool(options)
        self.assertEqual(tool["query"], "from logs | limit 50")

    def test_cassandra_and_scylla_read_targets_configured_table(self):
        for engine in ("cassandra", "scylladb"):
            options = _options(PROFILES[engine]) | {"table": "users"}
            source = PROFILES[engine].configure(options, "p")
            self.assertEqual(source["hosts"], ["selected_host:9042"])
            tool = PROFILES[engine].reads[0].tool(options)
            self.assertEqual(tool["statement"], "SELECT * FROM users LIMIT 1")
            self.assertEqual(tool["type"], engine + "-cql")

    def test_couchbase_document_is_configured_key(self):
        options = {
            "host": "cb", "port": "8091", "bucket": "b", "scope": "s",
            "username": "reader", "document": "my-doc", "collection": "orders",
        }
        tool = PROFILES["couchbase"].reads[0].tool(options)
        self.assertEqual(tool["type"], "couchbase-sql")
        self.assertEqual(tool["statement"], 'SELECT RAW d FROM `orders` AS d USE KEYS "my-doc" LIMIT 1')

    def test_dgraph_read_is_read_only(self):
        tool = PROFILES["dgraph"].reads[0].tool({})
        self.assertEqual(tool["type"], "dgraph-dql")
        self.assertTrue(tool["isQuery"])


if __name__ == "__main__":
    unittest.main()
