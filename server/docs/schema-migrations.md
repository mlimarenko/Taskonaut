# Fresh baseline schema provisioning

Taskonaut has two independent PostgreSQL schema owners and one pinned SDK store:

| Owner | Schema setting | Revision | Receipt |
| --- | --- | --- | --- |
| Source/product (`server/app`) | `TASKONAUT_DATABASE_SCHEMA` | `2` | `schema_state(id=1, revision=2, dirty=0)` |
| Native execution (`server/native/src/taskonaut`) | `TASKONAUT_NATIVE_SCHEMA` | `taskonaut-baseline-v3` | `taskonaut_schema_versions(version, manifest)` |
| Pinned Harness SDK | same native schema | SDK versions | `taskonaut_harness_schema` |

The source schema digest is the single entry in `app/schema_versions.json`.
The native schema digest is the manifest of the current ORM inventory written by
`taskonaut.product_schema`.

Current published process heads live in one mutable
`taskonaut_agent_graph_publications` row per graph; publishing replaces that row
under the draft version guard and the selection advisory lock. The immutable
`taskonaut_agent_graph_revisions` relation retains the previous head before
replacement or withdrawal and the exact targets of fixed dependency, delivery
and return references. History cannot recover earlier discarded heads and
does not make old revisions selectable for new chats. Admission
retains only pins reachable from its selected entry and preserves the admitted
original publication. Admitted runs retain their exact manifest in
`taskonaut_agent_graph_admissions` and their pinned dependency bytes in
`taskonaut_agent_graph_closures`, so a later publication of the same graph cannot
change an admitted target. A fixed session/workspace choice and an automation
graph pin retain their exact bytes once when the pin becomes durable. An
unresolvable pin is refused instead of being repointed at the head.

The publication's `listed` field controls the user catalog. Removing a process
from the catalog does not change its digest, existing pins, or retirement checks.
New chat and automation choices must name a current listed revision. A saved
session or automation pin stays usable after unlisting or republication. A new
chat can also inherit the exact saved workspace default.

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
product-owned immutable triggers and the single `taskonaut-baseline-v3` receipt
in one transaction. The SDK then provisions its lazy stores and writes its own
receipt.

## Offline upgrade to Harness 1.0

Finish all turns on the previous image before upgrading Pydantic AI 2.59.0
and Harness 0.59.0 to 2.84.0 and 1.0.0. Use the normal stopped
`standalone-upgrade` or drained `apply-upgrade` command. Startup and
`--verify-only` never change the SDK receipt.

The installer checks the prior receipt and database structure, then adds
`agent_memory.write_metadata`, the memory path index and
`step_persistence_instructions` in the same transaction as the updated SDK
receipt. Existing messages and memories are not rewritten. If interrupted,
keep the roles stopped and retry the same upgrade. An unknown version or
changed structure is refused. Do not start the old SDK after the commit.

## Offline upgrade from native v2

Only the maintenance commands can replace a `taskonaut-baseline-v2` receipt.
For split installations, `apply-upgrade` requires the recorded drain, stopped
workers, the owner and writer locks, and the current source schema. For
standalone, `standalone-upgrade` requires the stopped installation and no
unsettled work. `--verify-only` refuses the transition.

The protected installation state must identify v2. After checking its single
receipt, manifest and structure, the installer records the target in
`installation.json`. It creates `taskonaut_personal_mcp_tokens`, replaces the
receipt and verifies v3 in one PostgreSQL transaction. It does not import any
tokens, rewrite existing rows or change the source or SDK schema.

If interrupted, keep the installation stopped and repeat the same maintenance
command with the same source and target revisions. Only a matching migration
intent allows recovery after the database commit. A partial table or mismatched
receipt is not adopted. Do not start a v2 image against a v3 database.

## Financial carry

Financial carry is one protected preactivation import of the whole request and
usage ledger. The same self-hashed receipt records full ledger counts, hashes,
the reference projection and the protected grant chain. It separately records a
source-validated `carried` subset with its own count and hash. Only that subset is
historical for native receipt recovery. The recovery poll waits until the
protected installation state records activation; then other rows in the
exported ledger are again eligible for ordinary polling.

A source with an existing carry must embed its unchanged original receipt and
full membership, including the count, hash and exact request bytes. The receipt's
target schemas must match the installation now being exported. An empty subset
requires explicit absence evidence bound to the source; missing or malformed
history is refused.

The initialized installation pins the target schema pair and connection
configuration. On the locked connection the installer compares the hash of
PostgreSQL's `system_identifier` and current `pg_database.oid` with the target
pin and with the independently read source identity. The two databases must
differ even when their schema names match. Different DSNs alone do not prove
separation.

## Runtime admission

Every role runs with `TASKONAUT_SCHEMA_MODE=verify`. The source check requires
exactly `schema_state = (2, 0)` and the material connection keys, uniqueness and
references of this baseline, read from `pg_catalog` with validated references to
the same schema; the native check requires the baseline receipt, a matching
manifest digest and matching structure. Runtime never upgrades a schema or
accepts a previous revision.
