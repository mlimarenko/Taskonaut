"""Fixed, read-only Toolbox profiles for NoSQL engines.

Every profile configures one native source (``type`` without ``kind`` or
``name``) and exposes only strictly fixed reads within the configured
resource (a configured key, collection, index or table). All option values
are strings; the secret is a single ``password``.
"""

from __future__ import annotations

from urllib.parse import quote

from .toolbox_profiles import Field, Profile, Read


def _tls(o):
    return {"tls": {"enabled": True}} if o.get("tls") == "require" else {}


# Cache — Redis (upstream source type "redis"; database is int).
REDIS = Profile(
    "Redis", "cache",
    (Field("host"), Field("port", "6379"), Field("database", "0"),
     Field("username", required=False), Field("tls", "disable", ("disable", "require")),
     Field("key")),
    lambda o, s: {
        "type": "redis", "address": [f'{o["host"]}:{o["port"]}'],
        **({"username": o["username"]} if o.get("username") else {}),
        **({"database": int(o["database"])} if o.get("database") else {}),
        **_tls(o),
        "password": s,
    },
    reads=(
        Read("get_value", "Read the value stored under the configured Redis key.",
             lambda o: {"type": "redis", "commands": [["GET", o["key"]]]}),
    ),
    probe=Read("ping", "Check the Redis connection with PING.",
               lambda o: {"type": "redis", "commands": [["PING"]]}),
)


# Cache — Valkey (upstream source type "valkey"; database is int, no TLS).
VALKEY = Profile(
    "Valkey", "cache",
    (Field("host"), Field("port", "6379"), Field("database", "0"),
     Field("username", required=False), Field("key")),
    lambda o, s: {
        "type": "valkey", "address": [f'{o["host"]}:{o["port"]}'],
        **({"username": o["username"]} if o.get("username") else {}),
        **({"database": int(o["database"])} if o.get("database") else {}),
        "password": s,
    },
    reads=(
        Read("get_value", "Read the value stored under the configured Valkey key.",
             lambda o: {"type": "valkey", "commands": [["GET", o["key"]]]}),
    ),
    probe=Read("ping", "Check the Valkey connection with PING.",
               lambda o: {"type": "valkey", "commands": [["PING"]]}),
)


# Documents — MongoDB (upstream source type "mongodb", standard mongodb:// URI).
MONGODB = Profile(
    "MongoDB", "documents",
    (Field("host"), Field("port", "27017"), Field("database"),
     Field("username"), Field("tls", "disable", ("disable", "require")),
     Field("collection"), Field("key")),
    lambda o, s: {
        "type": "mongodb",
        "uri": (f'mongodb://{quote(o["username"], safe="")}:{quote(s, safe="")}@'
                f'{o["host"]}:{o["port"]}/{o["database"]}'
                f'?tls={"true" if o["tls"] == "require" else "false"}&authSource={o["database"]}'),
    },
    reads=(
        Read("get_document", "Read one document from the configured collection by _id.",
             lambda o: {"type": "mongodb-find-one",
                        "database": o["database"], "collection": o["collection"],
                        "filterPayload": '{"_id": "' + o["key"] + '"}'}),
    ),
)


# Graph — Neo4j (upstream source type "neo4j", bolt URI).
NEO4J = Profile(
    "Neo4j", "graph",
    (Field("host"), Field("port", "7687"), Field("database", "neo4j"),
     Field("username"), Field("tls", "disable", ("disable", "require"))),
    lambda o, s: {
        "type": "neo4j", "uri": f'bolt{"+s" if o["tls"] == "require" else ""}://{o["host"]}:{o["port"]}',
        "user": o["username"], "password": s, "database": o["database"],
    },
    reads=(
        Read("run_cypher", "Run a fixed read-only Cypher statement against Neo4j.",
             lambda o: {"type": "neo4j-cypher",
                        "statement": "MATCH (n) RETURN n LIMIT 5"}),
    ),
)


# Graph — FalkorDB (upstream source type "falkordb").
FALKORDB = Profile(
    "FalkorDB", "graph",
    (Field("host"), Field("port", "6379"), Field("graph"),
     Field("username", required=False)),
    lambda o, s: {
        "type": "falkordb", "host": o["host"], "port": o["port"],
        "graph": o["graph"],
        **({"username": o["username"]} if o.get("username") else {}),
        "password": s,
    },
    reads=(
        Read("run_cypher", "Run a fixed read-only Cypher query against FalkorDB.",
             lambda o: {"type": "falkordb-cypher",
                        "statement": "MATCH (n) RETURN n LIMIT 5"}),
    ),
)


# Search — Elasticsearch (upstream source type "elasticsearch").
ELASTICSEARCH = Profile(
    "Elasticsearch", "search",
    (Field("host"), Field("port", "9200"), Field("username"),
     Field("tls", "disable", ("disable", "require")), Field("index")),
    lambda o, s: {
        "type": "elasticsearch",
        "addresses": [f'{"https" if o["tls"] == "require" else "http"}://{o["host"]}:{o["port"]}'],
        "username": o["username"], "password": s,
    },
    reads=(
        Read("search_index", "Run a fixed ES|QL query against the configured index.",
             lambda o: {"type": "elasticsearch-esql",
                        "query": 'from ' + o["index"] + ' | limit 50'}),
    ),
)


# Distributed — Cassandra (upstream source type "cassandra"; host:port in hosts).
CASSANDRA = Profile(
    "Cassandra", "distributed",
    (Field("host"), Field("port", "9042"), Field("keyspace"), Field("table"),
     Field("username")),
    lambda o, s: {
        "type": "cassandra", "hosts": [f'{o["host"]}:{o["port"]}'],
        "keyspace": o["keyspace"], "username": o["username"], "password": s,
    },
    reads=(
        Read("read_row", "Read one row from the configured table.",
             lambda o: {"type": "cassandra-cql",
                        "statement": 'SELECT * FROM ' + o["table"] + ' LIMIT 1'}),
    ),
)


# Distributed — ScyllaDB (upstream source type "scylladb"; host:port in hosts).
SCYLLADB = Profile(
    "ScyllaDB", "distributed",
    (Field("host"), Field("port", "9042"), Field("keyspace"), Field("table"),
     Field("username")),
    lambda o, s: {
        "type": "scylladb", "hosts": [f'{o["host"]}:{o["port"]}'],
        "keyspace": o["keyspace"], "username": o["username"], "password": s,
    },
    reads=(
        Read("read_row", "Read one row from the configured table.",
             lambda o: {"type": "scylladb-cql",
                        "statement": 'SELECT * FROM ' + o["table"] + ' LIMIT 1'}),
    ),
)


# Documents — Couchbase (upstream source type "couchbase"; only couchbase-sql).
COUCHBASE = Profile(
    "Couchbase", "documents",
    (Field("host"), Field("port", "11210"), Field("bucket"), Field("scope", "_default"),
     Field("collection", "_default"), Field("username"), Field("document")),
    lambda o, s: {
        "type": "couchbase", "connectionString": f'couchbase://{o["host"]}:{o["port"]}',
        "bucket": o["bucket"], "scope": o["scope"],
        "username": o["username"], "password": s,
    },
    reads=(
        Read("get_document", "Read one Couchbase document by the configured key.",
             lambda o: {"type": "couchbase-sql",
                        "statement": f'SELECT RAW d FROM `{o["collection"]}` AS d USE KEYS "{o["document"]}" LIMIT 1'}),
    ),
)


# Graph — Dgraph (upstream source type "dgraph").
DGRAPH = Profile(
    "Dgraph", "graph",
    (Field("host"), Field("port", "8080"), Field("username"), Field("namespace", "0"),
     Field("tls", "require", ("disable", "require"))),
    lambda o, s: {
        "type": "dgraph", "dgraphUrl": f'{"https" if o["tls"] == "require" else "http"}://{o["host"]}:{o["port"]}',
        "user": o["username"], "password": s,
        "namespace": int(o["namespace"]),
    },
    reads=(
        Read("run_dql", "Run a fixed read-only DQL query against Dgraph.",
             lambda o: {"type": "dgraph-dql",
                        "statement": "{ q(func: has(name), first: 10) { uid name } }",
                        "isQuery": True}),
    ),
)


PROFILES: dict[str, Profile] = {
    "redis": REDIS,
    "valkey": VALKEY,
    "mongodb": MONGODB,
    "neo4j": NEO4J,
    "falkordb": FALKORDB,
    "elasticsearch": ELASTICSEARCH,
    "cassandra": CASSANDRA,
    "scylladb": SCYLLADB,
    "couchbase": COUCHBASE,
    "dgraph": DGRAPH,
}
