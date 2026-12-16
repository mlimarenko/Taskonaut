"""Google Cloud Toolbox profiles and resource-specific operations."""

from .toolbox_profiles import Field, Profile, Read


def _read(name, description, tool_type, arguments=lambda _: {}):
    return Read(name, description, lambda _: {"type": tool_type}, arguments)


def _source(tool_type, **keys):
    return lambda options, _secret: {
        "type": tool_type, **{native: options[key] for native, key in keys.items()}
    }


def _bigquery(options, _secret):
    return {
        "type": "bigquery", "project": options["project"],
        "allowedDatasets": [options["dataset"]], "readOnly": True,
        "maxQueryResultRows": 50, "maximumBytesBilled": 1073741824,
    }


def _sample(options):
    return {
        "type": "bigquery-sql",
        "statement": f'SELECT * FROM `{options["project"]}.{options["dataset"]}.{options["table"]}` LIMIT 50',
    }


PROFILES: dict[str, Profile] = {
    "bigquery": Profile(
        "BigQuery", "cloud", (Field("project"), Field("dataset"), Field("table")),
        _bigquery, google=True, sql_executor="bigquery-execute-sql", reads=(
            _read("list_tables", "List tables in the selected dataset.", "bigquery-list-table-ids",
                  lambda o: {"project": o["project"], "dataset": o["dataset"], "limit": 100}),
            _read("get_table", "Get metadata for the selected table.", "bigquery-get-table-info",
                  lambda o: {"project": o["project"], "dataset": o["dataset"], "table": o["table"]}),
            Read("sample_table", "Read up to 50 rows from the selected table.", _sample),
        ),
    ),
    "bigtable": Profile(
        "Bigtable", "cloud", (Field("project"), Field("instance")),
        _source("bigtable", project="project", instance="instance"), google=True, reads=(
            _read("list_tables", "List tables in the selected instance.", "bigtable-list-tables"),
            _read("list_schemas", "List schemas in the selected instance.", "bigtable-list-schemas"),
        ),
    ),
    "firestore": Profile(
        "Firestore", "cloud", (Field("project"), Field("database", required=False), Field("collection")),
        lambda o, _: {"type": "firestore", "project": o["project"],
                      **({"database": o["database"]} if o.get("database") else {})},
        google=True, reads=(
            _read("list_collections", "List root collections in the selected database.",
                  "firestore-list-collections", lambda _: {"parentPath": ""}),
            _read("sample_collection", "Read up to 50 documents from the selected collection.",
                  "firestore-query-collection",
                  lambda o: {"collectionPath": o["collection"], "filters": [], "orderBy": "",
                             "limit": 50, "analyzeQuery": False}),
        ),
    ),
    "spanner": Profile(
        "Spanner", "cloud",
        (Field("project"), Field("instance"), Field("database"),
         Field("dialect", "googlesql", ("googlesql", "postgresql"))),
        _source("spanner", project="project", instance="instance", database="database", dialect="dialect"),
        google=True, sql_executor="spanner-execute-sql", reads=(
            _read("list_tables", "List table names in the selected database.", "spanner-list-tables",
                  lambda _: {"table_names": "", "output_format": "simple"}),
        ),
    ),
    "cloud_storage": Profile(
        "Cloud Storage", "cloud", (Field("project"), Field("bucket")),
        lambda o, _: {"type": "cloud-storage", "project": o["project"], "allowedBuckets": [o["bucket"]]},
        google=True, reads=(
            _read("list_objects", "List up to 100 objects in the selected bucket.",
                  "cloud-storage-list-objects", lambda o: {"bucket": o["bucket"], "max_results": 100}),
            _read("get_bucket", "Get metadata for the selected bucket.",
                  "cloud-storage-get-bucket-metadata", lambda o: {"bucket": o["bucket"]}),
        ),
    ),
    "dataproc": Profile(
        "Dataproc", "cloud", (Field("project"), Field("location")),
        _source("dataproc", project="project", region="location"), google=True, reads=(
            _read("list_clusters", "List clusters in the selected region.", "dataproc-list-clusters",
                  lambda _: {"pageSize": 100}),
            _read("list_jobs", "List jobs in the selected region.", "dataproc-list-jobs",
                  lambda _: {"pageSize": 100}),
        ),
    ),
    "alloydb_admin": Profile(
        "AlloyDB Admin", "cloud", (Field("project"), Field("location"), Field("cluster")),
        lambda o, _: {"type": "alloydb-admin", "defaultProject": o["project"], "readOnly": True},
        google=True, reads=(
            _read("list_instances", "List instances in the selected cluster.", "alloydb-list-instances",
                  lambda o: {"project": o["project"], "location": o["location"], "cluster": o["cluster"]}),
            _read("list_clusters", "List clusters in the selected location.", "alloydb-list-clusters",
                  lambda o: {"project": o["project"], "location": o["location"]}),
        ),
    ),
    "cloud_sql_admin": Profile(
        "Cloud SQL Admin", "cloud", (Field("project"), Field("instance")),
        lambda o, _: {"type": "cloud-sql-admin", "defaultProject": o["project"], "readOnly": True},
        google=True, reads=(
            _read("list_databases", "List databases in the selected instance.", "cloud-sql-list-databases",
                  lambda o: {"project": o["project"], "instance": o["instance"]}),
            _read("list_instances", "List instances in the selected project.", "cloud-sql-list-instances",
                  lambda o: {"project": o["project"]}),
        ),
    ),
    "cloud_healthcare": Profile(
        "Cloud Healthcare", "cloud", (Field("project"), Field("location"), Field("dataset")),
        _source("cloud-healthcare", project="project", region="location", dataset="dataset"),
        google=True, reads=(
            _read("get_dataset", "Get metadata for the selected healthcare dataset.", "cloud-healthcare-get-dataset"),
            _read("list_fhir_stores", "List FHIR stores in the selected dataset.", "cloud-healthcare-list-fhir-stores"),
            _read("list_dicom_stores", "List DICOM stores in the selected dataset.", "cloud-healthcare-list-dicom-stores"),
        ),
    ),
    "cloud_logging_admin": Profile(
        "Cloud Logging", "cloud", (Field("project"),),
        _source("cloud-logging-admin", project="project"), google=True, reads=(
            _read("list_logs", "List log names in the selected project.", "cloud-logging-admin-list-log-names",
                  lambda _: {"limit": 100}),
        ),
    ),
    "serverless_spark": Profile(
        "Serverless Spark", "cloud", (Field("project"), Field("location")),
        _source("serverless-spark", project="project", location="location"), google=True, reads=(
            _read("list_batches", "List batches in the selected location.", "serverless-spark-list-batches",
                  lambda _: {"pageSize": 100}),
            _read("list_sessions", "List sessions in the selected location.", "serverless-spark-list-sessions",
                  lambda _: {"pageSize": 100}),
        ),
    ),
}
