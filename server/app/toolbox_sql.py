"""Native Toolbox SQL sources and their exact dialect contracts."""

from __future__ import annotations

from .toolbox_profiles import SQL, Field, Profile

_MYSQL_TLS = {"disable": "false", "preferred": "preferred", "require": "true"}
_TLS_REQUIRE = {"disable": False, "require": True}
_MSSQL_TLS = {"disable": "disable", "require": "true", "strict": "strict"}
_COCKROACH_TLS = {"disable": "disable", "require": "require", "verify-full": "verify-full"}

_MYSQL_METADATA = """SELECT c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE' AND c.table_schema = DATABASE()
ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 10000"""

_MSSQL_METADATA = """SELECT TOP 10000 c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE' AND c.table_schema NOT IN ('sys', 'INFORMATION_SCHEMA')
ORDER BY c.table_schema, c.table_name, c.ordinal_position"""

_ORACLE_METADATA = """SELECT t.owner AS table_schema, t.table_name AS table_name, c.column_name AS column_name
FROM all_tables t
JOIN all_tab_columns c ON c.owner = t.owner AND c.table_name = t.table_name
WHERE t.owner NOT IN ('SYS', 'SYSTEM', 'XDB', 'CTXSYS', 'MDSYS', 'ORDSYS', 'OUTLN', 'DBSNMP', 'AUDSYS',
  'OJVMSYS', 'GSMADMIN_INTERNAL', 'LBACSYS', 'WMSYS', 'APPQOSSYS', 'DVSYS', 'ORDDATA', 'OLAPSYS', 'SYSMAN')
ORDER BY t.owner, t.table_name, c.column_id FETCH FIRST 10000 ROWS ONLY"""

_CLICKHOUSE_METADATA = """SELECT database AS table_schema, table AS table_name, name AS column_name
FROM system.columns
WHERE database = currentDatabase()
ORDER BY database, table, position LIMIT 10000"""

_COCKROACH_METADATA = """SELECT c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE' AND c.table_schema NOT IN ('pg_catalog', 'information_schema', 'crdb_internal')
ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 10000"""

_SNOWFLAKE_METADATA = """SELECT c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE' AND c.table_schema = CURRENT_SCHEMA()
ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 10000"""

_TRINO_METADATA = """SELECT c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE' AND c.table_schema = current_schema
ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 10000"""

POSTGRES_METADATA = """SELECT c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE' AND c.table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 10000"""

_FIREBIRD_METADATA = """SELECT CURRENT_USER AS table_schema, TRIM(r.RDB$RELATION_NAME) AS table_name, TRIM(f.RDB$FIELD_NAME) AS column_name
FROM RDB$RELATION_FIELDS f
JOIN RDB$RELATIONS r ON r.RDB$RELATION_NAME = f.RDB$RELATION_NAME
WHERE COALESCE(r.RDB$SYSTEM_FLAG, 0) = 0 AND r.RDB$VIEW_BLR IS NULL
ORDER BY TRIM(r.RDB$RELATION_NAME), f.RDB$FIELD_POSITION FETCH FIRST 10000 ROWS ONLY"""

_MINDSDB_METADATA = """SELECT c.table_schema, c.table_name, c.column_name
FROM information_schema.columns c
WHERE c.table_schema = ?
ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 10000"""


def _mysql(options, secret, *, query_params):
    return {
        "type": "mysql", "host": options["host"], "port": options["port"],
        "database": options["database"], "user": options["username"], "password": secret,
        "queryTimeout": "10s", "queryParams": query_params,
    }


def _mssql(options, secret):
    return {
        "type": "mssql", "host": options["host"], "port": options["port"],
        "database": options["database"], "user": options["username"], "password": secret,
        "encrypt": _MSSQL_TLS[options["tls"]],
    }


def _oracle(options, secret):
    return {
        "type": "oracle", "host": options["host"], "port": int(options["port"]),
        "serviceName": options["service"], "user": options["username"], "password": secret,
        "useOCI": False,
    }


def _clickhouse(options, secret):
    secure = _TLS_REQUIRE[options["tls"]]
    return {
        "type": "clickhouse", "host": options["host"], "port": options["port"],
        "database": options["database"], "user": options["username"], "password": secret,
        "protocol": "https" if secure else "http", "secure": secure,
    }


def _cockroachdb(options, secret):
    return {
        "type": "cockroachdb", "host": options["host"], "port": options["port"],
        "user": options["username"], "password": secret, "database": options["database"],
        "queryParams": {"sslmode": _COCKROACH_TLS[options["tls"]], "connect_timeout": "5"},
        "maxRetries": 1, "retryBaseDelay": "100ms",
        "readOnlyMode": True, "enableWriteMode": False, "maxRowLimit": 100,
        "queryTimeoutSec": 10, "enableTelemetry": False,
    }


def _tidb(options, secret):
    return {
        "type": "tidb", "host": options["host"], "port": options["port"],
        "database": options["database"], "user": options["username"], "password": secret,
        "ssl": _TLS_REQUIRE[options["tls"]],
    }


def _singlestore(options, secret):
    return {
        "type": "singlestore", "host": options["host"], "port": options["port"],
        "user": options["username"], "password": secret, "database": options["database"],
        "queryTimeout": "10s", "connectionParams": {"tls": _MYSQL_TLS[options["tls"]]},
    }


def _oceanbase(options, secret):
    return {
        "type": "oceanbase", "host": options["host"], "port": options["port"],
        "user": options["username"], "password": secret, "database": options["database"],
        "queryTimeout": "10s",
    }


def _snowflake(options, secret):
    return {
        "type": "snowflake", "account": options["account"], "user": options["username"],
        "password": secret, "database": options["database"], "schema": options["schema"],
        "warehouse": options.get("warehouse") or "COMPUTE_WH", "role": options.get("role") or "PUBLIC",
    }


def _trino(options, secret):
    return {
        "type": "trino", "host": options["host"], "port": options["port"],
        "user": options["username"], "password": secret,
        "catalog": options["catalog"], "schema": options["schema"], "queryTimeout": "10s",
        "sslEnabled": True,
    }


def _yugabytedb(options, secret):
    return {
        "type": "yugabytedb", "host": options["host"], "port": options["port"],
        "user": options["username"], "password": secret, "database": options["database"],
    }


def _firebird(options, secret):
    return {
        "type": "firebird", "host": options["host"], "port": options["port"],
        "database": options["database"], "user": options["username"], "password": secret,
    }


def _mindsdb(options, secret):
    # MindsDB 26.1 fails on COM_STMT_PREPARE. Let the MySQL driver bind values on the client.
    return _mysql(options, secret, query_params={"interpolateParams": "true"})


def _question(_index, _name, _kind):
    return "?"


def _dollar(index, _name, _kind):
    return f"${index}"


def _colon(index, _name, _kind):
    return f":{index}"


def _mssql_placeholder(_index, name, _kind):
    return f"@{name}"


PROFILES: dict[str, Profile] = {
    "mysql": Profile(
        "MySQL", "sql",
        (Field("host"), Field("port", "3306"), Field("database"), Field("username"),
         Field("tls", "disable", ("disable", "preferred", "require"))),
        lambda o, s: _mysql(o, s, query_params={"tls": _MYSQL_TLS[o["tls"]]}),
        sql=SQL("mysql-sql", _MYSQL_METADATA, "`", _question, "limit"),
    ),
    "mssql": Profile(
        "Microsoft SQL Server", "sql",
        (Field("host"), Field("port", "1433"), Field("database"), Field("username"),
         Field("tls", "require", ("disable", "require", "strict"))),
        _mssql,
        sql=SQL("mssql-sql", _MSSQL_METADATA, "[", _mssql_placeholder, "top"),
    ),
    "oracle": Profile(
        "Oracle", "sql",
        (Field("host"), Field("port", "1521"), Field("service"), Field("username")),
        _oracle,
        sql=SQL("oracle-sql", _ORACLE_METADATA, '"', _colon, "fetch"),
    ),
    "firebird": Profile(
        "Firebird", "sql",
        (Field("host"), Field("port", "3050"), Field("database"), Field("username")),
        _firebird,
        sql=SQL("firebird-sql", _FIREBIRD_METADATA, '"', _question, "fetch", qualified=False),
    ),
    "clickhouse": Profile(
        "ClickHouse", "analytics",
        (Field("host"), Field("port", "8443"), Field("database", "default"), Field("username", "default"),
         Field("tls", "require", ("disable", "require"))),
        _clickhouse,
        sql=SQL("clickhouse-sql", _CLICKHOUSE_METADATA, "`", _question, "limit"),
    ),
    "snowflake": Profile(
        "Snowflake", "analytics",
        (Field("account"), Field("database"), Field("schema"), Field("username"),
         Field("warehouse", "COMPUTE_WH", required=False), Field("role", "PUBLIC", required=False)),
        _snowflake,
        sql=SQL("snowflake-sql", _SNOWFLAKE_METADATA, '"', _question, "limit"),
    ),
    "trino": Profile(
        "Trino", "analytics",
        (Field("host"), Field("port", "8443"), Field("catalog"), Field("schema"),
         Field("username"), Field("tls", "require", ("require",))),
        _trino,
        sql=SQL("trino-sql", _TRINO_METADATA, '"', _question, "limit"),
    ),
    "mindsdb": Profile(
        "MindsDB", "analytics",
        (Field("host"), Field("port", "47335"), Field("database"), Field("username")),
        _mindsdb,
        sql=SQL("mysql-sql", _MINDSDB_METADATA, "`", _question, metadata_option="database"),
    ),
    "cockroachdb": Profile(
        "CockroachDB", "distributed",
        (Field("host"), Field("port", "26257"), Field("database"), Field("username"),
         Field("tls", "verify-full", ("verify-full", "require", "disable"))),
        _cockroachdb,
        sql=SQL("cockroachdb-sql", _COCKROACH_METADATA, '"', _dollar, "limit"),
    ),
    "tidb": Profile(
        "TiDB", "distributed",
        (Field("host"), Field("port", "4000"), Field("database"), Field("username"),
         Field("tls", "disable", ("disable", "require"))),
        _tidb,
        sql=SQL("tidb-sql", _MYSQL_METADATA, "`", _question),
    ),
    "singlestore": Profile(
        "SingleStore", "distributed",
        (Field("host"), Field("port", "3306"), Field("database"), Field("username"),
         Field("tls", "preferred", ("disable", "preferred", "require"))),
        _singlestore,
        sql=SQL("singlestore-sql", _MYSQL_METADATA, "`", _question),
    ),
    "oceanbase": Profile(
        "OceanBase", "distributed",
        (Field("host"), Field("port", "2881"), Field("database"), Field("username")),
        _oceanbase,
        sql=SQL("oceanbase-sql", _MYSQL_METADATA, "`", _question),
    ),
    "yugabytedb": Profile(
        "YugabyteDB", "distributed",
        (Field("host"), Field("port", "5433"), Field("database"), Field("username")),
        _yugabytedb,
        sql=SQL("yugabytedb-sql", POSTGRES_METADATA, '"', _dollar),
        # Toolbox has no yugabytedb-execute-sql. YSQL speaks PostgreSQL's wire protocol.
        sql_executor="postgres-execute-sql",
    ),
}
