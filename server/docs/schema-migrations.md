# Fresh baseline schema provisioning

Taskonaut has two independent PostgreSQL schema owners and one pinned SDK store:

| Owner | Schema setting | Revision | Receipt |
| --- | --- | --- | --- |
| Source/product (`server/app`) | `TASKONAUT_DATABASE_SCHEMA` | `2` | `schema_state(id=1, revision=2, dirty=0)` |
| Native execution (`server/native/src/taskonaut`) | `TASKONAUT_NATIVE_SCHEMA` | `taskonaut-baseline-v1` | `taskonaut_schema_versions(version, manifest)` |
| Pinned Harness SDK | same native schema | SDK versions | `taskonaut_harness_schema` |

The source schema digest is the single entry in `app/schema_versions.json`.
The native schema digest is the manifest of the current ORM inventory written by
`taskonaut.product_schema`.

Removing the Settings memory editor is not a schema change: saved memory records,
both schema revisions and their receipts stay as listed above.

## Empty-schema rule

Both product schemas are created only on an empty namespace. Provisioning never
adopts an existing table, never renames or backfills historical relations and
never resets a schema automatically. A non-empty source schema without a
matching `schema_state` receipt, or a non-empty native schema without the
matching baseline receipt, fails closed. The source migrator admits only an
empty schema, the current revision clean, or the current revision dirty from an
interrupted run; a receipt naming another revision is refused at migrate entry
before any dirty marker or DDL because this baseline has no reviewed
conversion. Only the exact baseline receipt may be verified again; the
operation is idempotent.

## Fresh install

For a new installation, use the protected setup service and its installation
state as described in [Docker installation](../deploy/docker/README.md).
It invokes `python -m taskonaut.deployment initialize`, which provisions the
native baseline before preparing and finalizing the source baseline. Do not run
the source migrator first against two empty schemas: authentication readiness
requires the native user table.

The native step creates the native schema, the current ORM tables/indexes/constraints, the
product-owned immutable triggers and the single `taskonaut-baseline-v1` receipt
in one transaction. The SDK then provisions its lazy stores and writes its own
receipt.

## Runtime admission

Every role runs with `TASKONAUT_SCHEMA_MODE=verify`. The source check requires
exactly `schema_state = (2, 0)` and the material connection keys, uniqueness and
references of this baseline, read from `pg_catalog` with validated references to
the same schema; the native check requires the baseline receipt, a matching
manifest digest and matching structure. There is no online migration registry,
compatibility chain or cutover flow in this baseline. A different schema
revision requires a new reviewed baseline and installation, not an in-place
upgrade.
