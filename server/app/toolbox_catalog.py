"""The form catalog and executable source definitions share a single allowlist."""

import re
from functools import cache

from . import toolbox_google, toolbox_nosql, toolbox_sql
from .toolbox_profiles import SQL, Field, Options, Profile

POSTGRES = Profile(
    "PostgreSQL", "sql",
    (Field("host"), Field("port", "5432"), Field("database"), Field("username"),
     Field("sslmode", "verify-full", ("verify-full", "require", "disable"))),
    lambda o, secret: {
        "type": "postgres", "host": o["host"], "port": o["port"], "database": o["database"],
        "user": o["username"], "password": secret, "connectTimeout": 5,
        "queryParams": {"sslmode": o["sslmode"], "default_transaction_read_only": "on", "statement_timeout": "10000"},
    },
    sql=SQL("postgres-sql", toolbox_sql.POSTGRES_METADATA, '"', lambda index, *_: f"${index}"),
)


def _iam_database(label: str, kind: str, sql: SQL | None) -> Profile:
    cluster = (Field("cluster"),) if kind == "alloydb-postgres" else ()
    return Profile(
        label, "cloud",
        (Field("project"), Field("location"), *cluster, Field("instance"), Field("database"),
         Field("ip_type", "public", ("public", "private", "psc"))),
        lambda o, _: {
            "type": kind, "project": o["project"], "region": o["location"], "instance": o["instance"],
            "database": o["database"], "ipType": o["ip_type"], "readOnly": True,
            **({"cluster": o["cluster"]} if cluster else {}),
        },
        sql=sql, google=True,
    )


@cache
def profiles() -> dict[str, Profile]:
    return {
        "postgres": POSTGRES, **toolbox_sql.PROFILES, **toolbox_nosql.PROFILES, **toolbox_google.PROFILES,
        "cloud_sql_postgres": _iam_database("Cloud SQL for PostgreSQL", "cloud-sql-postgres", POSTGRES.sql),
        "cloud_sql_mysql": _iam_database("Cloud SQL for MySQL", "cloud-sql-mysql", toolbox_sql.PROFILES["mysql"].sql),
        "alloydb_postgres": _iam_database("AlloyDB for PostgreSQL", "alloydb-postgres", POSTGRES.sql),
    }


def validate_options(engine: str, options: Options) -> Options:
    profile = profiles().get(engine)
    if not profile or engine == "postgres" or options.keys() - {f.key for f in profile.fields}:
        raise ValueError("Select a supported database and its connection fields.")
    normalized = {}
    for field in profile.fields:
        value = options.get(field.key, field.default)
        if not value and not field.required:
            normalized[field.key] = ""
            continue
        if field.choices:
            valid = value in field.choices
        elif field.key == "port":
            valid = re.fullmatch(r"[1-9][0-9]{0,4}", value) and int(value) <= 65535
        elif field.key == "host":
            valid = re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", value)
        elif engine == "oceanbase" and field.key == "username":
            valid = re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*(?:@[a-zA-Z0-9_][a-zA-Z0-9_-]*)?", value) and len(value) <= 255
        elif field.key == "namespace" or (field.key == "database" and profile.group == "cache"):
            valid = re.fullmatch(r"[0-9]{1,9}", value)
        elif field.key in {"key", "document"}:
            valid = re.fullmatch(r"[a-zA-Z0-9_.:-]{1,255}", value)
        elif engine in {"cassandra", "scylladb"} and field.key in {"keyspace", "table"}:
            valid = re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,47}", value)
        elif engine == "bigquery" and field.key in {"project", "dataset", "table"}:
            valid = re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,254}", value)
        else:
            valid = re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}", value)
        if engine == "mindsdb" and field.key == "database" and value.lower() in {
            "information_schema", "mysql", "performance_schema", "sys",
        }:
            raise ValueError("Select a non-system MindsDB database.")
        if not valid:
            raise ValueError(f"Invalid source field: {field.key}.")
        normalized[field.key] = value
    return normalized
